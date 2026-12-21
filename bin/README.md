# `acsbundle.jar`

`acsbundle.jar` es el archivo JAR del cliente **IBM i Access Client Solutions (ACS)** para IBM 
iSeries. Debe utilizarse junto con la instalación completa de ACS y una versión de Java compatible.

## Uso

Desde el directorio donde está instalado ACS, ejecútelo con:

```bash
java -jar acsbundle.jar
```

En Windows también puede iniciarse mediante el acceso directo o el script de lanzamiento
proporcionado por ACS. No se recomienda modificar ni extraer el JAR; manténgalo en el directorio de
instalación para que ACS pueda localizar sus recursos y componentes.

Para consultar las opciones disponibles en la versión instalada:

```bash
java -jar acsbundle.jar --help
```
