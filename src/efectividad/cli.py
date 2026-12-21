"""CLI principal para el proceso de efectividad SMS.

Uso:
    efectividad process --fecha 20251022
    efectividad process --desde 20251001 --hasta 20251015
    efectividad report --fecha 20251022
    efectividad download --limite-dias 18
    efectividad clean --fecha 20251022
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional
import polars as pl

import typer

from efectividad.config import load_config
from efectividad.exporter import generate_length_report, generate_reports
from efectividad.loader import load_gestor, load_vendor
from efectividad.logger import setup_logger
from efectividad.storage import delete_date, read_parquet, list_dates
from efectividad.transformer import generate_effectiveness, generate_global_report
from efectividad.utils import OSTransfersController, SFTPManager
from efectividad.validator import check_effectiveness, validate_result_effectiveness

app = typer.Typer(
    name="efectividad",
    help="""
▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄\n
▄▖▐▘    ▗ ▘  ▘ ▌   ▌
▙▖▜▘█▌▛▘▜▘▌▌▌▌▛▌▀▌▛▌
▙▖▐ ▙▖▙▖▐▖▌▚▘▌▙▌█▌▙▌
▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄\n

Generador de reportes de efectividad SMS.
""",
    add_completion=False,
)
log = setup_logger()


def _date_range(desde: str, hasta: str) -> list[str]:
    """Genera lista de fechas YYYYMMDD entre desde y hasta (inclusive)."""
    start = datetime.strptime(desde, "%Y%m%d")
    end = datetime.strptime(hasta, "%Y%m%d")
    dates = []
    current = start
    while current <= end:
        dates.append(current.strftime("%Y%m%d"))
        current += timedelta(days=1)
    return dates


def _resolve_dates(
    fecha: Optional[str],
    desde: Optional[str],
    hasta: Optional[str],
    yesterday: bool = False,
) -> list[str]:
    """Resuelve las fechas a procesar según las opciones CLI."""
    if fecha:
        return [fecha]

    if desde and hasta:
        return _date_range(desde, hasta)

    if desde and not hasta:
        return _date_range(desde, desde)

    if yesterday:
        dt = datetime.now() - timedelta(days=1)
        return [dt.strftime("%Y%m%d")]

    dt = datetime.now() - timedelta(days=1)
    return [dt.strftime("%Y%m%d")]


# ---------------------------------------------------------------------------
# process: Flujo completo de efectividad
# ---------------------------------------------------------------------------


@app.command()
def process(
    *,
    fecha: Optional[str] = typer.Option(
        None, "--fecha", "-f", help="Fecha específica (YYYYMMDD)"
    ),
    desde: Optional[str] = typer.Option(
        None, "--desde", "-d", help="Fecha inicio rango (YYYYMMDD)"
    ),
    hasta: Optional[str] = typer.Option(
        None, "--hasta", "-h", help="Fecha fin rango (YYYYMMDD)"
    ),
    skip_transfers: bool = typer.Option(
        False, "--skip-transfers", "-st", help="Omitir descarga de transferencias AS400"
    ),
    skip_vendor: bool = typer.Option(
        False, "--skip-vendor", "-sv", help="Omitir descarga de proveedores"
    ),
    env: str = typer.Option("dev", "--env", "-e", help="Entorno de configuración"),
) -> None:
    """Ejecuta el proceso completo: carga gestor → vendor → efectividad → validación."""
    cfg = load_config(env)
    base_path: Path = cfg["paths"]["data"]
    transfer_dir: Path = cfg["paths"]["transfer"]
    vendor_dir: Path = cfg["paths"]["vendor"]

    dates = _resolve_dates(fecha, desde, hasta, yesterday=True)
    statuses = cfg.get("statuses", [])
    checks = cfg.get("validation_checks", {})
    gestor_columns = cfg.get("gestor_columns", [])
    vendor_columns = cfg.get("vendor_columns", [])

    log.info("Procesando %d fecha(s): %s", len(dates), ", ".join(dates))

    for date_str in dates:
        log.info("===== INICIO %s =====", date_str)

        # 1. Transferencias AS400 (si aplica)
        if not skip_transfers:
            log.info(">> 1/7 Descargando transferencias AS400...")
            _run_transfers(cfg, transfer_dir, date_str)
        else:
            log.info(">> 1/7 Transferencias omitidas (--skip-transfers)")

        # 1.1 Desacrga archivos sftp (si aplica)
        if not skip_vendor:
            log.info(">> 2/7 Descargando archivos proveedor...")
            _sftp_download(cfg, date_str, compress=False)
        else:
            log.info(">> 2/7 Archivos proveedor omitidos (--skip-vendor)")

        # 2. Cargar gestor
        log.info(">> 3/7 Cargando datos del gestor...")
        if not skip_transfers:
            load_gestor(
                transfer_dir,
                base_path,
                date_str,
                gestor_columns=gestor_columns,
            )

        # 3. Cargar vendor
        log.info(">> 4/7 Cargando datos del vendor...")
        if not skip_vendor:
            load_vendor(
                vendor_dir,
                base_path,
                date_str,
                vendor_columns=vendor_columns,
            )

        # 4. Generar efectividad
        log.info(">> 5/7 Generando consolidado de efectividad...")
        consol = generate_effectiveness(base_path, date_str)

        # 5. Generar reporte global
        log.info(">> 6/7 Generando reporte global...")
        generate_global_report(consol, base_path, date_str, statuses)

        # Validación
        log.info(">>> Validando resultados...")
        result_check = check_effectiveness(base_path, date_str, checks)
        validate_result_effectiveness(cfg, date_str, result_check)

        log.info("===== COMPLETADO %s =====", date_str)

    log.info("Proceso finalizado para %d fecha(s)", len(dates))


# ---------------------------------------------------------------------------
# report: Genera reportes de exportación
# ---------------------------------------------------------------------------


@app.command()
def report(
    fecha: Optional[str] = typer.Option(
        None, "--fecha", "-f", help="Fecha específica (YYYYMMDD)"
    ),
    desde: Optional[str] = typer.Option(
        None, "--desde", "-d", help="Fecha inicio rango (YYYYMMDD)"
    ),
    hasta: Optional[str] = typer.Option(
        None, "--hasta", "-h", help="Fecha fin rango (YYYYMMDD)"
    ),
    env: str = typer.Option("dev", "--env", "-e", help="Entorno de configuración"),
) -> None:
    """Genera reportes Excel de efectividad."""
    cfg = load_config(env)
    base_path: Path = cfg["paths"]["data"]

    dates = _resolve_dates(fecha, desde, hasta)
    other_reports = cfg.get("other_reports", {})

    for date_str in dates:
        log.info("Generando reportes para %s...", date_str)

        files = generate_reports(cfg, date_str, cfg["output_columns"], other_reports)
        for f in files:
            log.info("  → %s", f)

        log.info("Generando reporte de longitudes...")
        generate_length_report(base_path, date_str)

    log.info("Reportes completados")


# ---------------------------------------------------------------------------
# download: Descarga archivos desde SFTP
# ---------------------------------------------------------------------------


@app.command()
def download(
    fecha: Optional[str] = typer.Option(
        None, "--fecha", "-f", help="Fecha específica (YYYYMMDD)"
    ),
    desde: Optional[str] = typer.Option(
        None, "--desde", "-d", help="Fecha inicio rango (YYYYMMDD)"
    ),
    hasta: Optional[str] = typer.Option(
        None, "--hasta", "-h", help="Fecha fin rango (YYYYMMDD)"
    ),
    skip_compress: bool = typer.Option(
        False,
        "--skip-compress",
        "-sc",
        help="Omitir compresión de archivos descargados",
    ),
    env: str = typer.Option("dev", "--env", "-e", help="Entorno de configuración"),
) -> None:
    """Descarga archivos vendor desde el servidor SFTP."""
    cfg = load_config(env)
    dates = _resolve_dates(fecha, desde, hasta, yesterday=True)

    for date_str in dates:
        log.info("Descargando archivos para %s...", date_str)
        _sftp_download(cfg, date_str, compress=not skip_compress)


# ---------------------------------------------------------------------------
# clean: Elimina datos procesados
# ---------------------------------------------------------------------------


@app.command()
def clean(
    fecha: Optional[str] = typer.Option(
        None, "--fecha", "-f", help="Fecha específica (YYYYMMDD)"
    ),
    desde: Optional[str] = typer.Option(
        None, "--desde", "-d", help="Fecha inicio rango (YYYYMMDD)"
    ),
    hasta: Optional[str] = typer.Option(
        None, "--hasta", "-h", help="Fecha fin rango (YYYYMMDD)"
    ),
    env: str = typer.Option("dev", "--env", "-e", help="Entorno de configuración"),
) -> None:
    """Elimina datos procesados para una fecha o rango de fechas."""
    cfg = load_config(env)
    base_path: Path = cfg["paths"]["data"]

    dates = _resolve_dates(fecha, desde, hasta)
    tables = ["gestor", "vendor", "consolidado", "reporte"]

    for date_str in dates:
        log.info("Eliminando datos para %s...", date_str)
        for table in tables:
            deleted = delete_date(base_path, table, date_str)
            if deleted:
                log.info("  Eliminado: %s/%s", table, date_str)

    log.info("Limpieza completada")


# ---------------------------------------------------------------------------
# status: Muestra fechas disponibles en almacenamiento
# ---------------------------------------------------------------------------


@app.command()
def status(
    tabla: str = typer.Option("reporte", "--tabla", "-t", help="Tabla a consultar"),
    env: str = typer.Option("dev", "--env", "-e", help="Entorno de configuración"),
) -> None:
    """Muestra las fechas disponibles en el almacenamiento Parquet."""
    cfg = load_config(env)
    base_path: Path = cfg["paths"]["data"]

    dates = list_dates(base_path, tabla)
    if not dates:
        log.info("No hay datos para la tabla '%s'", tabla)
        return

    log.info("Fechas disponibles en '%s':", tabla)
    for d in dates:
        lf = read_parquet(base_path, tabla, d)

        efec = (
            lf.filter(pl.col("Estado_Operadora") == "EXITOSO")
            .group_by(["Estado_Operadora"])
            .agg(pl.len().alias("count"))
        )
        total = lf.select(pl.len()).collect().item()
        efectivos = efec.collect().get_column("count").item()

        log.info(
            "  %s → %d registros: %.2f%% efectivos",
            d,
            total,
            (efectivos / total) * 100 if total > 0 else 0.0,
        )


@app.command()
def status_config(
    env: str = typer.Option("dev", "--env", "-e", help="Entorno de configuración"),
) -> None:
    """Muestra las fechas disponibles en el almacenamiento Parquet."""
    cfg = load_config(env)
    base_path: Path = cfg["paths"]["data"]

    typer.echo(cfg["sftp"])
    typer.echo(cfg["as400"])


# ---------------------------------------------------------------------------
# Helpers internos
# ---------------------------------------------------------------------------


def _run_transfers(cfg: dict, transfer_dir: Path, date_str: str) -> None:
    """Ejecuta la descarga de transferencias AS400 para una fecha."""
    as400_cfg = cfg.get("as400", {})
    transfers = OSTransfersController(
        transfer_folder=transfer_dir,
        as400_user=as400_cfg.get("user", ""),
        as400_pass=as400_cfg.get("password", ""),
        acsbundle_path=as400_cfg.get("acsbundle_path", "./.cfg/acsbundle.jar"),
    )
    transfers.acsbundle_init()
    # Configurar filtros de transferencia
    for file_name in cfg["as400"].get("transfer_icons", []):
        transfers.set_config_transfer(
            file_name,
            config_section="SQL",
            config_key="Where",
            config_value="S1XX84G <> 'COLPUSHSMS' "
            + "AND S1XX84W NOT IN ('0000000000','0') "
            + f"AND S1Z141Q2 = '{date_str}'",
        )
        transfers.acsbundle_download()


def _sftp_download(
    cfg: dict,
    date_str: str,
    compress: bool = True,
) -> None:
    """Descarga archivos vendor desde el servidor SFTP."""
    sftp_cfg = cfg["sftp"]
    vendor_dir: Path = cfg["paths"]["vendor"]

    sftp = SFTPManager(
        host=sftp_cfg["host"],
        port=sftp_cfg["port"],
        uid=sftp_cfg["uid"],
        pwd=sftp_cfg["pwd"],
        remote_path=cfg.get("sftp", {}).get(
            "remote_path", "./LINK MOBILE LINKMBL BTS_ SMS/"
        ),
        local_dir=vendor_dir,
    )

    files = sftp.get_files_list()
    available = sorted(files, reverse=True)

    if not available:
        log.warning("No hay archivos disponibles en SFTP")
        return

    # Descargar el archivo requerido por date_str si existe, sino el más reciente
    selected = next((f for f in available if date_str in f), available[0])
    sftp.download_file(selected, compress=compress)
