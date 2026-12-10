# esp32-s3-cam

Camara de vigilancia con ESP32-S3: detecta movimiento, sube los eventos a un servidor y se ve desde una app movil (Flutter, carpeta `projectcam`).

```
ESP32-S3 (src/main.cpp)  --HTTPS-->  server/server.py  <--HTTPS--  App (projectcam)
 captura, movimiento, SD              videos, alertas, login        login, camaras, video en vivo
```

## Servidor (`server/`)

```
python3 server.py   # solo libreria estandar; ffmpeg instalado para generar los mp4
# opcional: pip install ultralytics  (detecta personas, vehiculos y animales; sin eso guarda todos los eventos)
```

Configuracion: archivo `server/.env` (no se sube a git) y variables de entorno.

| Variable | Para que |
|---|---|
| `SMTP_USER`, `SMTP_PASS` | Cuenta de Gmail que envia el codigo de verificacion (clave de aplicacion). **Esa cuenta es la administradora.** |
| `LIVE_DELAY` (0.5) | Retraso minimo del video en vivo (s). Sube solo si la red se atrasa. |
| `LIVE_MAX` (1.5) | Tope al que sube ese retraso. |
| `LIVE_MAXAGE` (2.0) | Una foto con mas de estos segundos desde que se tomo nunca se muestra en vivo. |
| `PORT`, `CAM_DB`, `SEGMENT`, `KEEP` | Puerto, base de datos, segundos por video, videos guardados por camara. |

Acceso: la app inicia sesion con correo + contrasena + codigo que llega al correo (`/auth/*`). La sesion vale 8 horas. El token de administrador que se imprime en el primer arranque sigue sirviendo como respaldo (`python3 server.py --reset-admin` genera otro).

## Camara (`src/main.cpp`)

1. En `include/secrets.h`: `WIFI_SSID`, `WIFI_PASS`, `SERVER_URL` (no hay token: se recibe al emparejar).
2. Flashear: `pio run -t upload`.
3. Sin emparejar, la camara muestra por serial un **codigo de 8 caracteres**. En la app: *Mis camaras -> icono de camara -> escribir el codigo y un nombre*.

Consola por el puerto serial (115200), o con `camconsola` en cmd: `status`, `code` (otro codigo), `reset` (borra el emparejamiento y reinicia).

## Como esta pensado el video

- La camara captura a ~20 fotos/s (320x240). Por el servidor sube los eventos con movimiento y, **ademas, todo el tiempo que alguien este mirando** (cada 3 s pregunta a `/watch`; esas fotos son solo para ver en vivo, no se graban). La grabacion continua queda en la SD.
- La subida va por 3 conexiones HTTPS en paralelo; el servidor reordena los lotes (`X-Seq`).
- Si la red no alcanza, la camara manda 1 de cada 2 (o 4) fotos, parejo, en vez de congelar. La cola es corta para que el atraso no crezca.
- Cada lote lleva el reloj de la camara (`X-Now`): el servidor sabe la hora real de captura de cada foto y no muestra en vivo nada de mas de `LIVE_MAXAGE` segundos.
- La app se reconecta sola y marca **EN VIVO** o **SIN TRANSMISION** segun reciba imagen.

**Video directo en la red local:** la camara tambien sirve su video en `http://<IP de la camara>:81/stream?key=<clave>` (la clave cambia en cada arranque; `status` por serial muestra la direccion completa). Cada 20 s la camara avisa su IP y clave al servidor (`/cam/info`), que se las da a la app en la lista de camaras. La app prueba primero esa direccion (2 s); si no responde (esta fuera de casa) usa el servidor, y muestra **EN VIVO · RED LOCAL** cuando va directo. Sirve a un espectador a la vez y va por HTTP plano dentro de tu red.

Limite conocido (solo por el servidor): la subida de la ESP32 por HTTPS es de unas decenas de KB/s; con mucho movimiento llegan ~10 fotos/s. Para mas, hace falta conexion directa en la misma red o menos bytes por foto.

## Memoria de la camara

Cada conexion HTTPS abierta ocupa ~40 KB y la ESP32 tiene poca RAM interna: por eso hay 3 conexiones de subida fijas y las consultas (`/watch`, `/cam/info`, `/want`) cierran su conexion al terminar. Si se abren demasiadas, los envios fallan con `-1`. La linea de estado por serial muestra la memoria libre (`memoria libre ... minima ... bloque ...`); la minima no deberia bajar de ~30 KB.

## Diagnostico

- Serial de la camara: cada 5 s imprime senal, fotos por segundo capturadas, ms por envio y lotes perdidos.
- Log del servidor: avisa (`/frames cam N: ...`) si un lote tarda mas de 1 s en llegar por la red o mas de 0.3 s en procesarse, para ver de que lado esta el cuello de botella.
