"""Decide si un evento es real: busca personas, vehiculos y animales en sus fotos y llama a notify(foto, texto, camara).

Un evento solo cuenta si el modelo lo confirma (el servidor descarta los que no). Reglas contra falsas alarmas:
- personas y animales: deben verse en DETECT_HITS fotos analizadas (2), o una sola si el modelo esta muy seguro (DETECT_STRONG)
- vehiculos: solo si se mueven, aunque sea despacio: se compara contra donde se vio por primera vez (un carro estacionado no cuenta)
- se ignora lo muy pequeno o lejano (DETECT_MIN_AREA)
Es opcional: sin `pip install ultralytics` el servidor funciona igual y guarda todos los eventos.
Variables: DETECT_MODEL (yolov8n.pt), DETECT_CONF (0.5), DETECT_EVERY (0.5 s entre fotos analizadas),
ALERT_COOLDOWN (15 s por categoria), DETECT_REAPPEAR (10 s: si algo desaparece y vuelve, se avisa otra vez),
DETECT_HITS (2), DETECT_STRONG (0.75), DETECT_MIN_AREA (0.004 = 0.4 % de la foto), DETECT_MOVE_IOU (0.85: menos solape = se movio).
"""
import io, os, queue, threading, time

MODEL = os.environ.get("DETECT_MODEL", "yolov8n.pt")  # se descarga solo la primera vez (~6 MB)
CONF = float(os.environ.get("DETECT_CONF", 0.5))
EVERY = float(os.environ.get("DETECT_EVERY", 0.5))
COOLDOWN = float(os.environ.get("ALERT_COOLDOWN", 15))
REAPPEAR = float(os.environ.get("DETECT_REAPPEAR", 10))
HITS = int(os.environ.get("DETECT_HITS", 2))
STRONG = float(os.environ.get("DETECT_STRONG", 0.75))
MIN_AREA = float(os.environ.get("DETECT_MIN_AREA", 0.004))
MOVE_IOU = float(os.environ.get("DETECT_MOVE_IOU", 0.85))

# nombre del modelo -> (en español, letra de categoria: p persona, v vehiculo, a animal)
CLASSES = {
    "person": ("persona", "p"),
    "bicycle": ("bicicleta", "v"), "car": ("carro", "v"), "motorcycle": ("moto", "v"),
    "bus": ("autobus", "v"), "truck": ("camion", "v"),
    "bird": ("pajaro", "a"), "cat": ("gato", "a"), "dog": ("perro", "a"), "horse": ("caballo", "a"),
    "sheep": ("oveja", "a"), "cow": ("vaca", "a"), "elephant": ("elefante", "a"), "bear": ("oso", "a"),
    "zebra": ("cebra", "a"), "giraffe": ("jirafa", "a"),
}

_q = queue.Queue(maxsize=1)
_enabled = False
_last_submit = {}  # camara -> hora de la ultima foto analizada
_events = {}   # evento -> {ok, hits, seen, refs, letters}
_alerted = {}  # (camara, letra) -> hora del ultimo aviso


def _state(event):
    return _events.setdefault(event, {"ok": False, "hits": {}, "seen": {}, "refs": {}, "letters": set()})


def enabled():
    return _enabled


def confirmed(event):
    """True si el modelo ya confirmo que el evento es real."""
    return _events.get(event, {}).get("ok", False)


def mark(event):
    """Marca un evento como confirmado (continuacion de uno largo que se parte en archivos)."""
    _state(event)["ok"] = True


def notify(photo, text, cam=0):
    """Lo reemplaza el servidor para guardar la alerta en el portal; solo imprime si se usa suelto."""
    print("ALERTA:", text)


def _cam(event):
    """El evento es (camara, inicio) cuando viene del servidor; cualquier otra cosa cuenta como la camara 0."""
    return event[0] if isinstance(event, tuple) else 0


def submit(jpg, event):
    """Manda una foto a analizar (maximo una cada EVERY segundos; si el modelo va atrasado, se descarta)."""
    now = time.time()
    cam = _cam(event)
    if not _enabled or now - _last_submit.get(cam, 0) < EVERY:
        return
    try:
        _q.put_nowait((jpg, event))
        _last_submit[cam] = now
    except queue.Full:
        pass


def tags(event):
    """Letras de lo detectado (p, v, a) y olvida el evento. Van al nombre del video."""
    return "".join(sorted(_events.pop(event, {}).get("letters", ())))


def _iou(a, b):
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union else 0


def analyze(model, jpg, event):
    from PIL import Image
    res = model.predict(Image.open(io.BytesIO(jpg)), imgsz=480, conf=CONF, verbose=False)[0]
    h, w = res.orig_shape
    boxes = {}  # nombre -> [(caja, confianza)]
    for box in res.boxes:
        name = res.names[int(box.cls)]
        x1, y1, x2, y2 = box.xyxy[0].tolist()
        if name in CLASSES and (x2 - x1) * (y2 - y1) >= MIN_AREA * w * h:
            boxes.setdefault(name, []).append(((x1, y1, x2, y2), float(box.conf)))

    st = _state(event)
    count = {}  # lo que cuenta en esta foto: nombre -> (cantidad, mejor confianza)
    for name, found in boxes.items():
        if CLASSES[name][1] == "v":  # vehiculos: solo si se mueven
            refs = st["refs"].get(name)  # donde se han visto en este evento; None = primera vez
            if refs is None:
                st["refs"][name] = [b for b, _ in found]  # puede estar estacionado: no cuenta todavia
                found = []
            else:
                found = [f for f in found if all(_iou(f[0], r) < MOVE_IOU for r in refs)]
                st["refs"][name] = (refs + [b for b, _ in found])[-50:]
        if found:
            count[name] = (len(found), max(c for _, c in found))
    real = []  # nombres confirmados
    for name, (_, conf) in count.items():
        st["hits"][name] = st["hits"].get(name, 0) + 1
        letter = CLASSES[name][1]
        if letter == "v" or st["hits"][name] >= HITS or conf >= STRONG:
            st["ok"] = True
            st["letters"].add(letter)
            real.append(name)
    if not real:
        return

    now = time.time()
    new = [n for n in real if now - st["seen"].get(n, -1e9) > REAPPEAR and now - _alerted.get((_cam(event), CLASSES[n][1]), -1e9) >= COOLDOWN]
    st["seen"].update({n: now for n in real})
    if not new:
        return
    for n in new:
        _alerted[(_cam(event), CLASSES[n][1])] = now
    buf = io.BytesIO()
    Image.fromarray(res.plot()[..., ::-1]).save(buf, "JPEG")  # foto con los recuadros
    lo_visto = ", ".join(f"{CLASSES[n][0]}{f' ×{count[n][0]}' if count[n][0] > 1 else ''} ({count[n][1] * 100:.0f} %)" for n in new)
    notify(buf.getvalue(), f"Detectado: {lo_visto}", _cam(event))


def _worker():
    global _enabled
    try:
        from ultralytics import YOLO
        model = YOLO(MODEL)
    except Exception as e:
        print("Deteccion desactivada:", e)
        return
    _enabled = True
    print("Deteccion lista:", MODEL)
    while True:
        jpg, event = _q.get()
        try:
            analyze(model, jpg, event)
        except Exception as e:
            print("Error al analizar:", e)


def start():
    threading.Thread(target=_worker, daemon=True).start()
