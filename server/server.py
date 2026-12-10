"""Recibe fotos de varias camaras, guarda videos y los entrega a la app.

Uso:  python3 server.py   (ffmpeg instalado para generar mp4). No lleva variables de token.
      python3 server.py --reset-admin   genera otro token de administrador (el anterior deja de servir)

La app entra con correo + contrasena + codigo por correo (/auth/*); la cuenta de SMTP_USER es administrador
y su token de sesion sirve igual que el de administrador.

Todos los tokens viven en cameras.db, solo como hash (cabecera X-Token o ?token=):
  administrador  = se genera en el primer arranque y se imprime UNA vez en el log; ve los videos, y crea/borra camaras
  camara         = uno por camara, se entrega al emparejarla con la app

Camara (token de camara):
POST /frame, /frames  envia una foto o un lote  |  GET /want, POST /upload?name=  grabacion completa pedida

Emparejar (sin token escrito en la camara):
POST /pair/start   la camara pide un codigo  |  GET /pair/poll?code=  recibe su token cuando la reclaman
POST /pair/claim?code=X&name=Y   (administrador) reclama el codigo, crea la camara

Administrador:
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
import collections, hashlib, hmac, json, os, re, secrets, select, shutil, smtplib, socket, sqlite3, struct, subprocess, sys, threading, time
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).parent
for _l in (ROOT / ".env").read_text().splitlines() if (ROOT / ".env").exists() else []:  # SMTP_USER=... / SMTP_PASS=...
    if "=" in _l and not _l.startswith("#"):
        os.environ.setdefault(*_l.split("=", 1))
DIR = ROOT / "videos"  # videos/<id de camara>/
ALERTS = ROOT / "alerts"
DB = Path(os.environ.get("CAM_DB", ROOT / "cameras.db"))
SEGMENT = int(os.environ.get("SEGMENT", 120))  # segundos maximos por video: un evento largo aparece por partes
LIVE_DELAY = float(os.environ.get("LIVE_DELAY", 0.5))  # retraso minimo del video en vivo
LIVE_MAX = float(os.environ.get("LIVE_MAX", 1.5))      # tope al que sube solo el retraso si la red se atrasa
LIVE_MAXAGE = float(os.environ.get("LIVE_MAXAGE", 2.0))  # una foto con mas segundos desde que se tomo NO se muestra: lo mostrado siempre es reciente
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
db.execute("CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, name TEXT NOT NULL, pw TEXT NOT NULL,"
           " code TEXT, code_exp REAL, tries INTEGER NOT NULL DEFAULT 0)")
db.execute("CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, email TEXT NOT NULL, created REAL NOT NULL)")
db.commit()
dblock = threading.Lock()
tokens = {}  # hash del token -> id de camara (cache para no consultar la base en cada foto)
names = {}   # id -> nombre
lan = {}     # id -> (ip local, clave, hora): donde se ve la camara directo, si la app esta en su misma red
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


SESSION_TTL = 8 * 3600  # la sesion de la app vale 8 horas


def is_admin_session(token):
    """Sesion iniciada con correo+codigo (vigente, 8 h); es administrador la cuenta que envia los correos (SMTP_USER)."""
    with dblock:
        db.execute("DELETE FROM sessions WHERE created < ?", (time.time() - SESSION_TTL,))
        row = db.execute("SELECT email FROM sessions WHERE token_hash = ?", (hash_token(token),)).fetchone()
    return bool(row) and row[0] == os.environ.get("SMTP_USER", "").lower()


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
    lan.pop(cid, None)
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


# ---------------------------------------------------------------- usuarios de la app (registro, login + codigo por correo)
CODE_TTL, CODE_TRIES = 600, 5  # el codigo vale 10 min y se anula tras 5 intentos fallidos
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


def pw_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    return salt + ":" + hashlib.scrypt(password.encode(), salt=salt.encode(), n=2**14, r=8, p=1).hex()


def send_code(email, code):
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = "Tu codigo de verificacion ProjectCam", os.environ["SMTP_USER"], email
    msg.set_content(f"Tu codigo es {code}. Vale {CODE_TTL // 60} minutos. Si no fuiste tu, ignora este correo.")
    # ponytail: envio sincrono por peticion; cola/hilo si Gmail tarda o hay mucho trafico
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=15) as s:
        s.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        s.send_message(msg)


def register_user(name, email, password):
    with dblock:
        if db.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
            return False
        db.execute("INSERT INTO users (email, name, pw) VALUES (?, ?, ?)", (email, name, pw_hash(password)))
        db.commit()
    return True


def start_login(email, password):
    """Si el correo y la contrasena son validos, manda un codigo al correo. Devuelve True/False."""
    with dblock:
        row = db.execute("SELECT pw FROM users WHERE email = ?", (email,)).fetchone()
    salt = row[0].split(":")[0] if row else "x"
    ok = hmac.compare_digest(pw_hash(password, salt), row[0] if row else "")  # mismo costo exista o no el usuario
    if not ok:
        return False
    code = f"{secrets.randbelow(10**6):06d}"
    with dblock:
        db.execute("UPDATE users SET code = ?, code_exp = ?, tries = 0 WHERE email = ?",
                   (hash_token(code), time.time() + CODE_TTL, email))
        db.commit()
    send_code(email, code)
    return True


def finish_login(email, code):
    """Valida el codigo y devuelve un token de sesion (solo su hash queda en la base), o None."""
    with dblock:
        row = db.execute("SELECT code, code_exp, tries FROM users WHERE email = ?", (email,)).fetchone()
        if not row or not row[0] or row[1] < time.time() or row[2] >= CODE_TRIES:
            return None
        if not hmac.compare_digest(hash_token(code), row[0]):
            db.execute("UPDATE users SET tries = tries + 1 WHERE email = ?", (email,))
            db.commit()
            return None
        token = secrets.token_urlsafe(24)
        db.execute("UPDATE users SET code = NULL WHERE email = ?", (email,))  # un codigo sirve una sola vez
        db.execute("INSERT INTO sessions (token_hash, email, created) VALUES (?, ?, ?)", (hash_token(token), email, time.time()))
        db.commit()
    return token


# ---------------------------------------------------------------- emparejar camaras sin token escrito
# La camara pide un codigo, lo muestra, y la app (administrador) lo reclama; la camara recibe su token una sola vez.
PAIR_TTL = 600
pairs = {}  # codigo -> {"exp": hora, "name": None|str, "token": None|str}
plock = threading.Lock()


def pair_start():
    now = time.time()
    with plock:
        for c in [c for c, p in pairs.items() if p["exp"] < now]:
            del pairs[c]
        if len(pairs) >= 50:  # ponytail: tope contra spam desde internet; limitar por IP si hace falta
            return None
        code = "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
        pairs[code] = {"exp": now + PAIR_TTL, "token": None}
    return code


def pair_poll(code):
    """404 vencido/desconocido, 204 esperando, 200 + token (una sola vez)."""
    with plock:
        p = pairs.get(code)
        if not p or p["exp"] < time.time():
            pairs.pop(code, None)
            return 404, b""
        if not p["token"]:
            return 204, b""
        del pairs[code]
        return 200, p["token"].encode()


def pair_claim(code, name):
    with plock:
        p = pairs.get(code.upper())
        if not p or p["exp"] < time.time() or p["token"]:
            return None
        cid, p["token"] = create_camera(name)
        return cid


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
        self.recent = collections.deque(maxlen=300)  # (numero, ms, jpg, hora de captura) para /live
        self.latest = None
        self.viewers = 0  # espectadores de /live ahora mismo
        self.wanted = []
        self.boot, self.nextseq, self.held = None, 0, {}  # lotes de /frames que llegaron antes que el anterior
        self.seqlock = threading.Lock()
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

    def add_batch(self, boot, seq, frames, base=None, live=False):
        """La camara sube por varias conexiones a la vez: los lotes pueden llegar desordenados; aqui se reordenan por seq."""
        with self.seqlock:
            if boot != self.boot:  # la camara se reinicio: numeracion nueva
                self.boot, self.nextseq, self.held = boot, 0, {}
            if seq >= self.nextseq:
                self.held[seq] = (frames, time.time(), base, live)
            self.flush()

    def flush(self):
        """Entrega los lotes en orden; si falta uno por mas de 1 s (su envio fallo) sigue sin el. Llamar con seqlock."""
        while self.held:
            if self.nextseq in self.held:
                frames, _, base, live = self.held.pop(self.nextseq)
                self.nextseq += 1
                for jpg, ms in frames:
                    self.add_frame(jpg, ms, base + ms / 1000 if base else None, live)
            elif time.time() - min(h[1] for h in self.held.values()) > 1 or len(self.held) > 6:
                self.nextseq = min(self.held)
            else:
                break

    # ms = reloj de la camara, da los fps reales aunque las fotos lleguen en rafaga
    def add_frame(self, jpg, ms, cap=None, live=False):
        if live:  # fotos solo para ver en vivo: no se graban ni se analizan
            self.latest = jpg
            return self.publish(jpg, ms, cap)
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
        self.publish(jpg, ms, cap)

    def publish(self, jpg, ms, cap):
        with self.cond:
            self.frameno += 1
            self.recent.append((self.frameno, ms, jpg, cap or time.time()))  # cap = hora (del servidor) en que la camara tomo la foto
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
                with cam.seqlock:
                    cam.flush()  # un lote que esperaba a otro perdido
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
        if role == "admin" and ((h := admin_hash()) and hmac.compare_digest(hash_token(got), h) or is_admin_session(got)):
            return True
        cid = tokens.get(hash_token(got)) if role == "cam" else None
        if cid:
            touch(cid)
            return cid
        self.close_connection = True
        self.reply(401)
        return None

    def client_gone(self):
        r, _, _ = select.select([self.connection], [], [], 0)
        try:
            return bool(r) and self.connection.recv(1, socket.MSG_PEEK) == b""
        except OSError:
            return True

    def json(self, obj):
        self.reply(200, json.dumps(obj).encode(), "application/json")

    @staticmethod
    def cam_id(qs):
        c = qs.get("cam", [""])[0]
        return int(c) if c.isdigit() and int(c) in names else None

    def auth(self, path):
        """Rutas publicas de la app: registro, login (manda codigo) y verificacion del codigo."""
        size = int(self.headers.get("Content-Length") or 0)
        try:
            b = json.loads(self.rfile.read(size)) if 0 < size <= 4096 else {}
            email, password = str(b.get("email", "")).strip().lower(), str(b.get("password", ""))
            if not EMAIL.fullmatch(email):
                return self.reply(400)
            if path == "/auth/register":
                name = str(b.get("name", "")).strip()[:60]
                if not name or len(password) < 8:
                    return self.reply(400)
                return self.reply(200 if register_user(name, email, password) else 409)
            if path == "/auth/login":
                return self.reply(200 if start_login(email, password) else 401)
            token = finish_login(email, str(b.get("code", "")))
            return self.json({"token": token}) if token else self.reply(401)
        except (ValueError, AttributeError):
            return self.reply(400)
        except (smtplib.SMTPException, OSError, KeyError) as e:  # sin SMTP configurado o Gmail rechazo
            print("Error al enviar el correo:", e, flush=True)
            return self.reply(502)

    def do_POST(self):
        url = urlparse(self.path)
        if url.path in ("/auth/register", "/auth/login", "/auth/verify"):
            return self.auth(url.path)
        if url.path == "/pair/start":  # la camara pide su codigo
            code = pair_start()
            return self.reply(200, code.encode()) if code else self.reply(503)
        who = self.need("cam" if url.path in ("/frame", "/frames", "/upload", "/cam/info") else "admin")
        if not who:
            return
        size = int(self.headers.get("Content-Length") or 0)
        qs = parse_qs(url.query)
        name = qs.get("name", [""])[0]
        if url.path == "/cam/info" and 0 < size <= 200:  # la camara avisa su IP local y su clave de video directo
            info = {k: v[0] for k, v in parse_qs(self.rfile.read(size).decode("ascii", "ignore")).items()}
            if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", info.get("ip", "")) and re.fullmatch(r"[0-9a-f]{16}", info.get("key", "")):
                lan[who] = (info["ip"], info["key"], time.time())
                return self.reply(200)
            return self.reply(400)
        if url.path == "/frame" and 0 < size <= 1_000_000:
            jpg = self.rfile.read(size)
            if not jpg.startswith(b"\xff\xd8"):
                return self.reply(400)
            get_cam(who).add_frame(jpg, int(self.headers.get("X-Ms") or 0))
            return self.reply(200)
        if url.path == "/frames" and 0 < size <= 2_000_000:  # lote: [largo u32][ms u32][jpeg]...
            t0 = time.time()
            body = self.rfile.read(size)
            t1 = time.time()
            cam, off, frames = get_cam(who), 0, []
            while off + 8 <= len(body):
                n, ms = struct.unpack_from("<II", body, off)
                jpg = body[off + 8:off + 8 + n]
                if len(jpg) != n or not jpg.startswith(b"\xff\xd8"):
                    return self.reply(400)
                frames.append((jpg, ms))
                off += 8 + n
            seq, boot, xnow = self.headers.get("X-Seq"), self.headers.get("X-Boot"), self.headers.get("X-Now", "")
            # hora del servidor en que el reloj de la camara marcaba 0: con ella cada foto tiene su hora real de captura
            base = time.time() - int(xnow) / 1000 if xnow.isdigit() else None
            live = self.headers.get("X-Live") == "1"
            if seq and seq.isdigit() and boot:
                cam.add_batch(boot, int(seq), frames, base, live)
            else:  # camara con firmware viejo: sin numeracion
                for jpg, ms in frames:
                    cam.add_frame(jpg, ms, base + ms / 1000 if base else None, live)
            if t1 - t0 > 1 or time.time() - t1 > 0.3:  # diagnostico: cuanto tarda la red en traer el lote y cuanto el servidor en procesarlo
                print(f"/frames cam {who}: {size // 1024} KB en {t1 - t0:.1f}s de red, {time.time() - t1:.2f}s de proceso", flush=True)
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
        if url.path == "/pair/claim" and (cid := pair_claim(qs.get("code", [""])[0], name.strip()[:40] or "Camara")):
            return self.json({"id": cid, "name": name.strip()[:40] or "Camara"})
        if url.path == "/pair/claim":
            return self.reply(404)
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
        if path == "/pair/poll":  # la camara pregunta si ya la reclamaron
            code, body = pair_poll(qs.get("code", [""])[0])
            return self.reply(code, body)
        if path == "/watch":  # la camara pregunta si alguien la esta mirando (1) para transmitir aunque no haya movimiento
            cid = self.need("cam")
            if not cid:
                return
            return self.reply(200, b"1" if get_cam(cid).viewers > 0 else b"0")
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
            def direct(i):  # direccion de video directo en la red local, si la camara la aviso hace poco
                ip, key, t = lan.get(i, (None, None, 0))
                return f"http://{ip}:81/stream?key={key}" if ip and now - t < 90 else None
            return self.json([{"id": i, "name": n, "last_seen": heard.get(i), "online": now - heard.get(i, 0) < ONLINE, "lan": direct(i)}
                              for i, n in sorted(names.items())])
        cid = self.cam_id(qs)
        if path == "/live" and cid:  # video en vivo: cada foto se empuja apenas llega
            cam = get_cam(cid)
            self.close_connection = True
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # sin juntar fotos en un paquete
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")  # nginx no debe juntar las fotos antes de mandarlas
            self.end_headers()
            with cam.cond:
                seen = cam.frameno
            delay = LIVE_DELAY  # margen de este espectador: sube si la red se atrasa y baja poco a poco al minimo
            with cam.cond:
                cam.viewers += 1
            try:
                while True:
                    with cam.cond:
                        cam.cond.wait_for(lambda: cam.frameno != seen, 1)
                        todo = [f for f in cam.recent if f[0] > seen][-200:]
                    if not todo:
                        if self.client_gone():  # sin fotos no hay escritura que falle: se mira si el cliente cerro la conexion
                            return
                        continue
                    seen = todo[-1][0]
                    for _, ms, jpg, cap in todo:
                        now = time.time()
                        if now - cap > LIVE_MAXAGE:  # foto vieja: no se muestra, mejor saltar a lo reciente que mostrar el pasado
                            continue
                        due = cap + delay  # cada foto sale a su ritmo real, "delay" despues de que se tomo
                        if due < now - 0.1:  # llego tarde: se agranda el margen para que no se repita
                            delay = min(delay + now - due, LIVE_MAX)
                        else:
                            delay = max(LIVE_DELAY, delay - 0.008)
                        time.sleep(max(0, cap + delay - now))
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpg) + jpg + b"\r\n")
            except OSError:
                return
            finally:
                with cam.cond:
                    cam.viewers -= 1
        if path == "/live.jpg" and cid and get_cam(cid).latest:
            return self.reply(200, get_cam(cid).latest, "image/jpeg")
        if path == "/status":  # la app avisa que camaras estan grabando un evento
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
