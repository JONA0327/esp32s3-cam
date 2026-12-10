"""Recibe fotos de varias camaras, guarda videos y los entrega a la pagina/app.

Uso:  python3 server.py   (ffmpeg instalado para generar mp4). No lleva variables de token.
      python3 server.py --reset-admin   genera otro token de administrador (el anterior deja de servir)

Todos los tokens viven en cameras.db, solo como hash (cabecera X-Token o ?token=):
  administrador  = se genera en el primer arranque y se imprime UNA vez en el log; ve la pagina,
                   los videos, y crea/borra camaras
  camara         = uno por camara, se genera en la pagina

Camara (token de camara):
POST /frame, /frames  envia una foto o un lote  |  GET /want, POST /upload?name=  grabacion completa pedida

Administrador:
GET  /                         pagina web
GET  /cameras                  lista de camaras (JSON)
POST /cameras/create?name=X    crea una camara y devuelve su token (solo se ve esta vez)
POST /cameras/delete?id=N      borra la camara (su token deja de servir; los videos quedan)
GET  /live?cam=N               video en vivo (MJPEG, para <img>)  |  GET /live.jpg?cam=N  ultima foto
GET  /videos?cam=N             lista de videos (JSON); "full-*" = grabacion completa traida de la SD
GET  /videos/<N>/<nombre>      descarga un video
POST /delete?cam=N&name=<video>.mp4          borra un video
POST /request?cam=N&name=<evento sin .mp4>   pide la grabacion completa de ese evento
GET  /alerts, /alerts/<id>.jpg               avisos de lo detectado (cada uno trae "cam")
POST /alerts/delete?id=<id>, /alerts/clear   quita una alerta o todas
GET  /status                   {"recording": [ids de camaras grabando un evento]}
"""
import detect
import collections, hashlib, hmac, json, os, re, secrets, shutil, socket, sqlite3, struct, subprocess, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).parent
DIR = ROOT / "videos"  # videos/<id de camara>/
ALERTS = ROOT / "alerts"
DB = Path(os.environ.get("CAM_DB", ROOT / "cameras.db"))
SEGMENT = int(os.environ.get("SEGMENT", 120))  # segundos maximos por video: un evento largo aparece por partes
LIVE_DELAY = float(os.environ.get("LIVE_DELAY", 0.4))  # retraso del video en vivo a cambio de que se vea parejo
KEEP = int(os.environ.get("KEEP", 288))        # videos guardados por camara
GAP = 6  # segundos sin fotos = termino el evento
ONLINE = 15  # segundos desde su ultima peticion para decir que una camara esta en linea

NAME = re.compile(r"\d{8}-\d{6}")
VIDEO = re.compile(r"(?:full-)?\d{8}-\d{6}(?:_\d+(?:_[pva]+)?)?\.mp4")  # _segundos_letras (p persona, v vehiculo, a animal)
NAME_REQ = re.compile(r"\d{8}-\d{6}(?:_\d+(?:_[pva]+)?)?")  # inicio y, opcional, duracion y lo detectado

# ---------------------------------------------------------------- camaras y tokens (SQLite)
# Solo se guarda el hash del token: si alguien lee la base, no puede hacerse pasar por una camara.
db = sqlite3.connect(DB, check_same_thread=False)
db.execute("CREATE TABLE IF NOT EXISTS cameras (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,"
           " token_hash TEXT NOT NULL UNIQUE, created REAL NOT NULL, last_seen REAL)")
db.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
db.commit()
dblock = threading.Lock()
tokens = {}  # hash del token -> id de camara (cache para no consultar la base en cada foto)
names = {}   # id -> nombre
heard = {}   # id -> hora de su ultima peticion
saved = {}   # id -> ultima vez que se guardo last_seen en la base


def hash_token(t):
    return hashlib.sha256(t.encode()).hexdigest()


def admin_hash():
    with dblock:
        row = db.execute("SELECT value FROM settings WHERE key = 'admin'").fetchone()
    return row[0] if row else None


def set_admin():
    """Genera un token de administrador nuevo (reemplaza al anterior) y lo devuelve; en la base solo queda el hash."""
    token = secrets.token_urlsafe(24)
    with dblock:
        db.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('admin', ?)", (hash_token(token),))
        db.commit()
    return token


def ensure_admin():
    """Primer arranque: crea el token de administrador y lo devuelve. Si ya existe, devuelve None."""
    return None if admin_hash() else set_admin()


def load_cameras():
    with dblock:
        rows = db.execute("SELECT id, name, token_hash, last_seen FROM cameras").fetchall()
    for cid, name, h, ls in rows:
        tokens[h], names[cid] = cid, name
        if ls:
            heard[cid] = ls


def create_camera(name):
    token = secrets.token_urlsafe(24)
    h = hash_token(token)
    with dblock:
        cid = db.execute("INSERT INTO cameras (name, token_hash, created) VALUES (?, ?, ?)", (name, h, time.time())).lastrowid
        db.commit()
    tokens[h], names[cid] = cid, name
    return cid, token


def delete_camera(cid):
    with dblock:
        db.execute("DELETE FROM cameras WHERE id = ?", (cid,))
        db.commit()
    for h in [h for h, i in tokens.items() if i == cid]:
        del tokens[h]
    names.pop(cid, None)
    heard.pop(cid, None)
    with camlock:
        cam = cams.pop(cid, None)
    if cam:  # cierra el evento que estuviera abierto para no dejar un archivo a medias
        with cam.lock:
            if cam.seg:
                cam.close_segment()


def touch(cid):
    now = time.time()
    heard[cid] = now
    if now - saved.get(cid, 0) > 60:  # a la base cada minuto, no en cada foto
        saved[cid] = now
        with dblock:
            db.execute("UPDATE cameras SET last_seen = ? WHERE id = ?", (now, cid))
            db.commit()


# ---------------------------------------------------------------- videos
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


class Cam:
    """Todo lo que cambia de una camara a otra: su evento abierto, su vista en vivo, sus pedidos."""

    def __init__(self, cid):
        self.id = cid
        self.dir = DIR / str(cid)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.cond = threading.Condition()  # avisa a los espectadores de /live que llego una foto
        self.frameno = 0
        self.recent = collections.deque(maxlen=64)  # (numero, ms, jpg) para /live
        self.latest = None
        self.wanted = []
        self.seg = None  # [ruta, hora_ultima_foto, cantidad, ms_primera, ms_ultima, hora_inicio]

    def close_segment(self):
        path, last, count, ms0, ms1, start = self.seg
        self.seg = None
        event = (self.id, start)
        fps = (count - 1) * 1000 / (ms1 - ms0) if ms1 > ms0 else 5
        ok = detect.confirmed(event)
        found = detect.tags(event)  # lo que detecto el modelo en el evento
        if detect.enabled() and not ok:  # solo hubo movimiento, el modelo no vio nada relevante: falsa alarma
            path.unlink(missing_ok=True)
            print(f"Evento descartado (camara {self.id}, sin personas, vehiculos ni animales):", path.stem)
            return
        # la duracion va en el nombre: la app la manda al pedir la grabacion completa del evento
        path = path.rename(path.with_name(f"{path.stem}_{int(last - start) + 1}{'_' + found if found else ''}.mjpeg"))
        threading.Thread(target=to_mp4, args=(path, fps)).start()
        for old in sorted(self.dir.iterdir(), key=lambda p: p.stat().st_mtime)[:-KEEP]:
            old.unlink(missing_ok=True)

    # ms = reloj de la camara, da los fps reales aunque las fotos lleguen en rafaga
    def add_frame(self, jpg, ms):
        with self.lock:
            now = time.time()
            carry = False
            if self.seg and now - self.seg[5] >= SEGMENT:
                carry = detect.confirmed((self.id, self.seg[5]))  # el evento sigue: la parte nueva hereda la confirmacion
                self.close_segment()
            if not self.seg:
                name = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now)) + ".mjpeg"
                self.seg = [self.dir / name, now, 0, ms, ms, now]
                if carry:
                    detect.mark((self.id, now))
            with open(self.seg[0], "ab") as f:
                f.write(jpg)
            self.seg[1], self.seg[2], self.seg[4], self.latest = now, self.seg[2] + 1, ms, jpg
            event = (self.id, self.seg[5])
        detect.submit(jpg, event)
        with self.cond:
            self.frameno += 1
            self.recent.append((self.frameno, ms, jpg))
            self.cond.notify_all()


cams = {}
camlock = threading.Lock()


def get_cam(cid):
    with camlock:
        if cid not in cams:
            cams[cid] = Cam(cid)
        return cams[cid]


# ---------------------------------------------------------------- alertas
# ponytail: la lista de alertas vive en memoria (se pierde al reiniciar); guardarla si hace falta historial
alock = threading.Lock()
alerts = collections.deque(maxlen=50)  # {id, t, text, cam}, de la mas vieja a la mas nueva


def add_alert(photo, text, cam=0):
    ALERTS.mkdir(exist_ok=True)
    now = time.time()
    with alock:
        last = alerts[-1]["id"] if alerts else 0
        alert = {"id": max(int(now * 1000), last + 1), "t": now, "text": text, "cam": cam}  # id siempre distinto
        if len(alerts) == alerts.maxlen:
            (ALERTS / f"{alerts[0]['id']}.jpg").unlink(missing_ok=True)
        alerts.append(alert)
    (ALERTS / f"{alert['id']}.jpg").write_bytes(photo)


detect.notify = add_alert


def watchdog():
    while True:
        time.sleep(3)
        for cam in list(cams.values()):
            try:
                with cam.lock:
                    if cam.seg and time.time() - cam.seg[1] > GAP:
                        cam.close_segment()
            except Exception as e:  # que un error no deje de cerrar eventos
                print("Error al cerrar el evento:", e)


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 30

    def reply(self, code, body=b"", ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def need(self, role):
        """Devuelve True (administrador) o el id de la camara si el token corresponde al rol; si no, responde 401."""
        got = self.headers.get("X-Token") or parse_qs(urlparse(self.path).query).get("token", [""])[0]
        if role == "admin" and (h := admin_hash()) and hmac.compare_digest(hash_token(got), h):
            return True
        cid = tokens.get(hash_token(got)) if role == "cam" else None
        if cid:
            touch(cid)
            return cid
        self.close_connection = True
        self.reply(401)
        return None

    def json(self, obj):
        self.reply(200, json.dumps(obj).encode(), "application/json")

    @staticmethod
    def cam_id(qs):
        c = qs.get("cam", [""])[0]
        return int(c) if c.isdigit() and int(c) in names else None

    def do_POST(self):
        url = urlparse(self.path)
        who = self.need("cam" if url.path in ("/frame", "/frames", "/upload") else "admin")
        if not who:
            return
        size = int(self.headers.get("Content-Length") or 0)
        qs = parse_qs(url.query)
        name = qs.get("name", [""])[0]
        if url.path == "/frame" and 0 < size <= 1_000_000:
            jpg = self.rfile.read(size)
            if not jpg.startswith(b"\xff\xd8"):
                return self.reply(400)
            get_cam(who).add_frame(jpg, int(self.headers.get("X-Ms") or 0))
            return self.reply(200)
        if url.path == "/frames" and 0 < size <= 2_000_000:  # lote: [largo u32][ms u32][jpeg]...
            body = self.rfile.read(size)
            cam, off = get_cam(who), 0
            while off + 8 <= len(body):
                n, ms = struct.unpack_from("<II", body, off)
                jpg = body[off + 8:off + 8 + n]
                if len(jpg) != n or not jpg.startswith(b"\xff\xd8"):
                    return self.reply(400)
                cam.add_frame(jpg, ms)
                off += 8 + n
            return self.reply(200)
        if url.path == "/upload" and NAME.fullmatch(name) and 0 < size <= 1 << 30:
            part = get_cam(who).dir / f"full-{name}.part"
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
        if url.path == "/cameras/create" and 1 <= len(name.strip()) <= 40:
            cid, token = create_camera(name.strip())
            return self.json({"id": cid, "name": name.strip(), "token": token})
        if url.path == "/cameras/delete" and qs.get("id", [""])[0].isdigit():
            delete_camera(int(qs["id"][0]))
            return self.reply(200)
        cid = self.cam_id(qs)
        if url.path == "/delete" and cid and VIDEO.fullmatch(name):
            (DIR / str(cid) / name).unlink(missing_ok=True)
            return self.reply(200)
        if url.path == "/request" and cid and NAME_REQ.fullmatch(name):
            cam = get_cam(cid)
            with cam.lock:
                if name not in cam.wanted:
                    cam.wanted.append(name)
            return self.reply(200)
        if url.path in ("/alerts/delete", "/alerts/clear"):
            ident = qs.get("id", [""])[0]
            with alock:
                gone = [a for a in alerts if url.path == "/alerts/clear" or str(a["id"]) == ident]
                for a in gone:
                    alerts.remove(a)
            for a in gone:
                (ALERTS / f"{a['id']}.jpg").unlink(missing_ok=True)
            return self.reply(200)
        self.close_connection = True
        self.reply(400)

    def do_GET(self):
        url = urlparse(self.path)
        path, qs = url.path, parse_qs(url.query)
        if path == "/":  # la pagina no lleva datos; los pide con el token
            return self.reply(200, (ROOT / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/want":  # la camara pregunta si pidieron la grabacion completa de un evento
            cid = self.need("cam")
            if not cid:
                return
            cam = get_cam(cid)
            with cam.lock:
                name = cam.wanted.pop(0) if cam.wanted else ""
            return self.reply(200, name.encode())
        if not self.need("admin"):
            return
        if path == "/cameras":
            now = time.time()
            return self.json([{"id": i, "name": n, "last_seen": heard.get(i), "online": now - heard.get(i, 0) < ONLINE}
                              for i, n in sorted(names.items())])
        cid = self.cam_id(qs)
        if path == "/live" and cid:  # video en vivo: cada foto se empuja apenas llega
            cam = get_cam(cid)
            self.close_connection = True
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # sin juntar fotos en un paquete
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with cam.cond:
                seen = cam.frameno
            offset = None  # hora del servidor - hora de la camara; ordena las fotos a su ritmo real
            try:
                while True:
                    with cam.cond:
                        cam.cond.wait_for(lambda: cam.frameno != seen, 15)
                        todo = [f for f in cam.recent if f[0] > seen][-40:]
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
        if path == "/live.jpg" and cid and get_cam(cid).latest:
            return self.reply(200, get_cam(cid).latest, "image/jpeg")
        if path == "/status":  # la pagina avisa que camaras estan grabando un evento
            rec = []
            for cam in list(cams.values()):
                with cam.lock:
                    if cam.seg and time.time() - cam.seg[1] < GAP and (not detect.enabled() or detect.confirmed((cam.id, cam.seg[5]))):
                        rec.append(cam.id)
            return self.json({"recording": rec})
        if path == "/alerts":
            with alock:
                return self.json(list(alerts)[::-1])  # la mas nueva primero
        m = re.fullmatch(r"/alerts/(\d+)\.jpg", path)
        if m and any(a["id"] == int(m[1]) for a in alerts):
            return self.reply(200, (ALERTS / f"{m[1]}.jpg").read_bytes(), "image/jpeg")
        if path == "/videos" and cid:
            return self.json(sorted(p.name for p in (DIR / str(cid)).glob("*.mp4")))
        m = re.fullmatch(r"/videos/(\d+)/((?:full-)?\d{8}-\d{6}(?:_\d+(?:_[pva]+)?)?\.mp4)", path)
        if m and (DIR / m[1] / m[2]).is_file():
            # ponytail: sin Range; para adelantar video o iOS, servir la carpeta con Caddy/nginx
            return self.reply(200, (DIR / m[1] / m[2]).read_bytes(), "video/mp4")
        self.reply(404)

    def log_message(self, fmt, *args):
        pass


load_cameras()

if __name__ == "__main__":
    if "--reset-admin" in sys.argv:
        print("Nuevo token de administrador (el anterior ya no sirve):", set_admin())
        raise SystemExit(0)
    if first := ensure_admin():  # flush: bajo systemd la salida se retiene si no
        print("=" * 60, "\nTOKEN DE ADMINISTRADOR (solo se muestra esta vez, guardalo):\n" + first, "\n" + "=" * 60, flush=True)
    DIR.mkdir(exist_ok=True)
    port = int(os.environ.get("PORT", 8000))
    threading.Thread(target=watchdog, daemon=True).start()
    detect.start()
    print(f"Escuchando en el puerto {port}; {len(names)} camara(s) registrada(s)", flush=True)
    ThreadingHTTPServer(("", port), Handler).serve_forever()
