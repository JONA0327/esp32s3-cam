"""Detecta personas, vehiculos y animales en las fotos de un evento y llama a notify(foto, texto).

Es opcional: sin `pip install ultralytics` el servidor funciona igual, solo que sin deteccion.
Variables: DETECT_MODEL (yolov8n.pt), DETECT_CONF (0.5),
DETECT_EVERY (1 s entre fotos analizadas), ALERT_COOLDOWN (15 s por categoria),
DETECT_REAPPEAR (10 s: si algo desaparece y vuelve a salir despues de esto, se avisa otra vez).
"""
import io, os, queue, threading, time

MODEL = os.environ.get("DETECT_MODEL", "yolov8n.pt")  # se descarga solo la primera vez (~6 MB)
CONF = float(os.environ.get("DETECT_CONF", 0.5))
EVERY = float(os.environ.get("DETECT_EVERY", 1.0))
COOLDOWN = float(os.environ.get("ALERT_COOLDOWN", 15))
REAPPEAR = float(os.environ.get("DETECT_REAPPEAR", 10))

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
_last_submit = 0.0
_found = {}   # evento -> letras de categoria detectadas
_seen = {}    # evento -> {nombre: ultima vez que se vio}
_alerted = {}  # letra -> hora del ultimo aviso


def notify(photo, text):
    """Lo reemplaza el servidor para guardar la alerta en el portal; solo imprime si se usa suelto."""
    print("ALERTA:", text)


def submit(jpg, event):
    """Manda una foto a analizar (maximo una cada EVERY segundos; si el modelo va atrasado, se descarta)."""
    global _last_submit
    now = time.time()
    if not _enabled or now - _last_submit < EVERY:
        return
    try:
        _q.put_nowait((jpg, event))
        _last_submit = now
    except queue.Full:
        pass


def tags(event):
    """Letras de lo detectado en el evento (p, v, a) y olvida el evento. Va al nombre del video."""
    _seen.pop(event, None)
    return "".join(sorted(_found.pop(event, ())))


def analyze(model, jpg, event):
    from PIL import Image
    res = model.predict(Image.open(io.BytesIO(jpg)), imgsz=480, conf=CONF, verbose=False)[0]
    best = {}
    for box in res.boxes:
        name = res.names[int(box.cls)]
        if name in CLASSES:
            best[name] = max(best.get(name, 0), float(box.conf))
    if not best:
        return
    seen = _seen.setdefault(event, {})
    for name in best:
        _found.setdefault(event, set()).add(CLASSES[name][1])
    now = time.time()
    new = [n for n in best if now - seen.get(n, -1e9) > REAPPEAR and now - _alerted.get(CLASSES[n][1], -1e9) >= COOLDOWN]
    seen.update({n: now for n in best})
    if not new:
        return
    for n in new:
        _alerted[CLASSES[n][1]] = now
    buf = io.BytesIO()
    Image.fromarray(res.plot()[..., ::-1]).save(buf, "JPEG")  # foto con los recuadros
    lo_visto = ", ".join(f"{CLASSES[n][0]} ({best[n] * 100:.0f} %)" for n in new)
    notify(buf.getvalue(), f"Detectado: {lo_visto}")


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
