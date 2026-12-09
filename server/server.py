"""Recibe fotos de la camara, guarda videos y los entrega a la app.

Uso:  CAM_TOKEN=un-secreto-largo python3 server.py   (ffmpeg instalado para generar mp4)

POST /frame          la camara envia un JPEG
GET  /               pagina web (en vivo + grabaciones)
GET  /live           video en vivo (MJPEG, para <img>)
GET  /live.jpg       ultima foto
GET  /videos         lista de videos (JSON); "full-*" = grabacion completa traida de la SD
GET  /videos/<name>  descarga un video
POST /frames         la camara envia un lote de fotos
POST /delete?name=<video>.mp4   borra un video
POST /request?name=<nombre del evento sin .mp4>   pide la grabacion completa de ese evento
GET  /alerts, /alerts/<id>.jpg   avisos de lo detectado (personas, vehiculos, animales)
POST /alerts/delete?id=<id>, /alerts/clear   quita una alerta o todas
GET  /status         {"recording": true} mientras se graba un evento
GET  /want, POST /upload?name=...    los usa la camara
Todo pide el token: cabecera X-Token o ?token=
"""
import detect
import collections, hmac, json, os, re, shutil, socket, struct, subprocess, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

TOKEN = os.environ.get("CAM_TOKEN", "")
DIR = Path(__file__).parent / "videos"
SEGMENT = int(os.environ.get("SEGMENT", 120))  # segundos maximos por video: un evento largo aparece por partes
LIVE_DELAY = float(os.environ.get("LIVE_DELAY", 0.4))  # retraso del video en vivo a cambio de que se vea parejo
KEEP = int(os.environ.get("KEEP", 288))        # videos guardados (288 x 5 min = 24 h)

lock = threading.Lock()
cond = threading.Condition()  # avisa a los espectadores de /live que llego una foto
frameno = 0
recent = collections.deque(maxlen=64)  # (numero, ms, jpg) para /live
wanted = []
NAME = re.compile(r"\d{8}-\d{6}")
VIDEO = re.compile(r"(?:full-)?\d{8}-\d{6}(?:_\d+(?:_[pva]+)?)?\.mp4")  # _segundos_letras (p persona, v vehiculo, a animal)
NAME_REQ = re.compile(r"\d{8}-\d{6}(?:_\d+(?:_[pva]+)?)?")  # inicio y, opcional, duracion y lo detectado
latest = None
ALERTS = Path(__file__).parent / "alerts"
alerts = collections.deque(maxlen=50)  # {id, t, text}, de la mas vieja a la mas nueva
seg = None  # [ruta, hora_ultima_foto, cantidad, ms_primera, ms_ultima, hora_inicio]
GAP = 6  # segundos sin fotos = termino el evento


def to_mp4(path, fps):
    if not shutil.which("ffmpeg"):
        return  # se queda el .mjpeg
    out = path.with_suffix(".mp4")
    r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "mjpeg", "-framerate", f"{fps:.2f}",
                        "-i", str(path), "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart", str(out)])
    if r.returncode == 0:
        path.unlink()


def records_to_mp4(part):
    """El cuerpo de /upload son fotos [largo u32][ms u32][jpeg]: arma el mjpeg, calcula los fps y convierte."""
    mj = part.with_suffix(".mjpeg")
    n = ms0 = ms1 = 0
    with open(part, "rb") as f, open(mj, "wb") as out:
        while len(h := f.read(8)) == 8:
            ln, ms = struct.unpack("<II", h)
            jpg = f.read(ln)
            if len(jpg) != ln or not jpg.startswith(b"\xff\xd8"):
                break
            out.write(jpg)
            ms0 = ms0 if n else ms
            ms1, n = ms, n + 1
    part.unlink()
    to_mp4(mj, (n - 1) * 1000 / (ms1 - ms0) if n > 1 and ms1 > ms0 else 5)


def close_segment():
    global seg
    path, last, count, ms0, ms1, start = seg
    seg = None
    fps = (count - 1) * 1000 / (ms1 - ms0) if ms1 > ms0 else 5
    # la duracion va en el nombre: la app la manda al pedir la grabacion completa del evento
    ok = detect.confirmed(start)
    found = detect.tags(start)  # lo que detecto el modelo en el evento
    if detect.enabled() and not ok:  # solo hubo movimiento, el modelo no vio nada relevante: falsa alarma
        path.unlink(missing_ok=True)
        print("Evento descartado (sin personas, vehiculos ni animales):", path.stem)
        return
    path = path.rename(path.with_name(f"{path.stem}_{int(last - start) + 1}{'_' + found if found else ''}.mjpeg"))
    threading.Thread(target=to_mp4, args=(path, fps)).start()
    for old in sorted(DIR.iterdir(), key=lambda p: p.stat().st_mtime)[:-KEEP]:
        old.unlink(missing_ok=True)


# ponytail: una sola camara; ms = reloj de la camara, da los fps reales aunque lleguen en rafaga
def add_frame(jpg, ms):
    global latest, seg
    with lock:
        now = time.time()
        carry = False
        if seg and now - seg[5] >= SEGMENT:
            carry = detect.confirmed(seg[5])  # el evento sigue: la parte nueva hereda la confirmacion
            close_segment()
        if not seg:
            seg = [DIR / (time.strftime("%Y%m%d-%H%M%S", time.gmtime(now)) + ".mjpeg"), now, 0, ms, ms, now]
            if carry:
                detect.mark(now)
        with open(seg[0], "ab") as f:
            f.write(jpg)
        seg[1], seg[2], seg[4], latest = now, seg[2] + 1, ms, jpg
        event = seg[5]
    detect.submit(jpg, event)
    global frameno
    with cond:
        frameno += 1
        recent.append((frameno, ms, jpg))
        cond.notify_all()


# ponytail: la lista de alertas vive en memoria (se pierde al reiniciar); guardarla si hace falta historial
def add_alert(photo, text):
    ALERTS.mkdir(exist_ok=True)
    now = time.time()
    with lock:
        last = alerts[-1]["id"] if alerts else 0
        alert = {"id": max(int(now * 1000), last + 1), "t": now, "text": text}  # siempre distinto
        if len(alerts) == alerts.maxlen:
            (ALERTS / f"{alerts[0]['id']}.jpg").unlink(missing_ok=True)
        alerts.append(alert)
    (ALERTS / f"{alert['id']}.jpg").write_bytes(photo)


detect.notify = add_alert


def watchdog():
    while True:
        time.sleep(3)
        try:
            with lock:
                if seg and time.time() - seg[1] > GAP:
                    close_segment()
        except Exception as e:  # que un error no deje de cerrar eventos
            print("Error al cerrar el evento:", e)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def reply(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        got = self.headers.get("X-Token") or parse_qs(urlparse(self.path).query).get("token", [""])[0]
        if hmac.compare_digest(got.encode(), TOKEN.encode()):
            return True
        self.close_connection = True
        self.reply(401)
        return False

    def do_POST(self):
        if not self.authorized():
            return
        size = int(self.headers.get("Content-Length") or 0)
        url = urlparse(self.path)
        name = parse_qs(url.query).get("name", [""])[0]
        if url.path == "/frame" and 0 < size <= 1_000_000:
            jpg = self.rfile.read(size)
            if not jpg.startswith(b"\xff\xd8"):
                return self.reply(400)
            add_frame(jpg, int(self.headers.get("X-Ms") or 0))
            return self.reply(200)
        if url.path == "/frames" and 0 < size <= 2_000_000:  # lote: [largo u32][ms u32][jpeg]...
            body = self.rfile.read(size)
            off = 0
            while off + 8 <= len(body):
                n, ms = struct.unpack_from("<II", body, off)
                jpg = body[off + 8:off + 8 + n]
                if len(jpg) != n or not jpg.startswith(b"\xff\xd8"):
                    return self.reply(400)
                add_frame(jpg, ms)
                off += 8 + n
            return self.reply(200)
        if url.path == "/delete" and VIDEO.fullmatch(name):
            (DIR / name).unlink(missing_ok=True)
            return self.reply(200)
        if url.path == "/alerts/delete" or url.path == "/alerts/clear":
            ident = parse_qs(url.query).get("id", [""])[0]
            with lock:
                gone = [a for a in alerts if url.path == "/alerts/clear" or str(a["id"]) == ident]
                for a in gone:
                    alerts.remove(a)
            for a in gone:
                (ALERTS / f"{a['id']}.jpg").unlink(missing_ok=True)
            return self.reply(200)
        if url.path == "/request" and NAME_REQ.fullmatch(name):
            with lock:
                if name not in wanted:
                    wanted.append(name)
            return self.reply(200)
        if url.path == "/upload" and NAME.fullmatch(name) and 0 < size <= 1 << 30:
            part = DIR / f"full-{name}.part"
            left = size
            with open(part, "wb") as f:
                while left:
                    chunk = self.rfile.read(min(left, 1 << 16))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            if left:
                part.unlink()
                self.close_connection = True
                return
            threading.Thread(target=records_to_mp4, args=(part,)).start()
            return self.reply(200)
        self.close_connection = True
        self.reply(400)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/":  # la pagina no lleva datos; los pide con el token
            return self.reply(200, (Path(__file__).parent / "index.html").read_bytes(), "text/html; charset=utf-8")
        if not self.authorized():
            return
        if path == "/live":  # video en vivo: cada foto se empuja apenas llega
            self.close_connection = True
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # sin juntar fotos en un paquete
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with cond:
                seen = frameno
            offset = None  # hora del servidor - hora de la camara; ordena las fotos a su ritmo real
            try:
                while True:
                    with cond:
                        cond.wait_for(lambda: frameno != seen, 15)
                        todo = [f for f in recent if f[0] > seen][-40:]
                    if not todo:
                        continue
                    seen = todo[-1][0]
                    for _, ms, jpg in todo:
                        now = time.time()
                        if offset is None or not now - 0.5 < offset + ms / 1000 < now + LIVE_DELAY + 1:
                            offset = now + LIVE_DELAY - ms / 1000  # primera foto, corte largo o nuevo evento
                        time.sleep(max(0, offset + ms / 1000 - now))
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpg) + jpg + b"\r\n")
            except OSError:
                return
        if path == "/live.jpg" and latest:
            return self.reply(200, latest, "image/jpeg")
        if path == "/status":  # la pagina avisa si hay un evento grabandose
            with lock:
                rec = bool(seg and time.time() - seg[1] < GAP and (not detect.enabled() or detect.confirmed(seg[5])))
            return self.reply(200, json.dumps({"recording": rec}).encode(), "application/json")
        if path == "/alerts":
            with lock:
                body = json.dumps(list(alerts)[::-1]).encode()  # la mas nueva primero
            return self.reply(200, body, "application/json")
        m = re.fullmatch(r"/alerts/(\d+)\.jpg", path)
        if m and any(a["id"] == int(m[1]) for a in alerts):
            return self.reply(200, (ALERTS / f"{m[1]}.jpg").read_bytes(), "image/jpeg")
        if path == "/want":
            with lock:
                name = wanted.pop(0) if wanted else ""
            return self.reply(200, name.encode())
        if path == "/videos":
            names = sorted(p.name for p in DIR.glob("*.mp4"))
            return self.reply(200, json.dumps(names).encode(), "application/json")
        m = re.fullmatch(r"/videos/((?:full-)?\d{8}-\d{6}(?:_\d+(?:_[pva]+)?)?\.mp4)", path)
        if m and (DIR / m[1]).is_file():
            # ponytail: sin Range; para adelantar video o iOS, servir la carpeta con Caddy/nginx
            return self.reply(200, (DIR / m[1]).read_bytes(), "video/mp4")
        self.reply(404)

    def log_message(self, fmt, *args):
        pass


if __name__ == "__main__":
    if len(TOKEN) < 12:
        raise SystemExit("Define CAM_TOKEN con 12 caracteres o mas")
    DIR.mkdir(exist_ok=True)
    port = int(os.environ.get("PORT", 8000))
    threading.Thread(target=watchdog, daemon=True).start()
    detect.start()
    print(f"Escuchando en el puerto {port}")
    ThreadingHTTPServer(("", port), Handler).serve_forever()
