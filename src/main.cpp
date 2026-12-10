#include <Arduino.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include "esp_camera.h"
#include "img_converters.h"
#include <SD_MMC.h>
#include <time.h>
#include <vector>
#include <algorithm>
#include <Preferences.h>
#include "secrets.h"  // WIFI_SSID, WIFI_PASS, SERVER_URL (el token ya no va aqui: se recibe al emparejar)

String camToken;  // se guarda en la memoria NVS al emparejar con la app

void forgetToken() {
  Preferences pr;
  pr.begin("cam", false);
  pr.remove("token");
  pr.end();
}

const uint32_t FRAME_MS = 50;       // objetivo 20 fotos por segundo (si la red o la camara no alcanzan, va mas lento)
const uint32_t HANG_MS = 20000;     // sigue enviando tantos ms despues del ultimo movimiento
const int UPLOAD_EVERY = 1;         // al servidor sube 1 de cada N fotos (la SD guarda todas); con QVGA caben todas en la red
const int PRE = 10;                 // fotos guardadas ANTES del movimiento (10 = 2 s)
const int PIXEL_TH = 40;            // cuanto debe cambiar un pixel para contar
const float MOTION_PCT = 2.0;       // % de pixeles cambiados que cuenta como movimiento

// ponytail: setInsecure cifra pero no valida el certificado; incrustar la CA raiz de Let's Encrypt si hace falta

// ---- Grabacion continua en la SD: /rec/AAAAMMDD-HHMMSS.mjpeg (hora UTC) ----
// Cada foto se guarda como [largo u32][ms u32][jpeg]; la hora de cada una = inicio del archivo + (ms - ms de la primera)
const uint32_t SEGMENT_S = 300;  // segundos por archivo
const float SD_FULL = 0.9;       // al pasar de este uso, borra los archivos mas viejos
const int EV_PAD_PRE = 5;        // segundos extra antes del evento al pedir la grabacion completa
const int EV_PAD_POST = 5;       // y despues
bool sdOk = false;
File rec;
char recName[16];
time_t recStart;
uint32_t lastFlush;
volatile bool rotateReq = false;

void closeRec() {
  if (rec) rec.close();
}

void freeSpace() {
  while (SD_MMC.usedBytes() > SD_MMC.totalBytes() * SD_FULL) {
    File dir = SD_MMC.open("/rec");
    String oldest;
    for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
      String n = f.name();
      if (oldest.isEmpty() || n < oldest) oldest = n;
    }
    dir.close();
    if (oldest.isEmpty()) return;
    SD_MMC.remove("/rec/" + oldest);
  }
}

void record(camera_fb_t *fb, uint32_t ms) {
  if (!sdOk) return;
  if (rotateReq) {
    closeRec();
    rotateReq = false;
  }
  time_t now = time(nullptr);
  if (now < 1700000000) return;  // la hora de internet aun no llega
  if (rec && now - recStart >= SEGMENT_S) closeRec();
  if (!rec) {
    freeSpace();
    struct tm t;
    gmtime_r(&now, &t);
    strftime(recName, sizeof recName, "%Y%m%d-%H%M%S", &t);
    char path[48];
    snprintf(path, sizeof path, "/rec/%s.mjpeg", recName);
    rec = SD_MMC.open(path, FILE_WRITE);
    if (!rec) return;
    recStart = now;
  }
  uint32_t hdr[2] = {(uint32_t)fb->len, ms};
  rec.write((uint8_t *)hdr, 8);
  rec.write(fb->buf, fb->len);
  if (ms - lastFlush > 1000) {
    rec.flush();
    lastFlush = ms;
  }
}

time_t nameEpoch(const String &n) {  // "AAAAMMDD-HHMMSS..." (UTC) -> segundos
  struct tm t = {};
  sscanf(n.c_str(), "%4d%2d%2d-%2d%2d%2d", &t.tm_year, &t.tm_mon, &t.tm_mday, &t.tm_hour, &t.tm_min, &t.tm_sec);
  t.tm_year -= 1900;
  t.tm_mon -= 1;
  return mktime(&t);  // TZ=UTC (ver setup)
}

struct Range { String path; size_t off, len; };

// Recorre solo las cabeceras del archivo y devuelve los bytes cuyas fotos caen entre from y to
bool scanRange(const String &path, time_t from, time_t to, Range &r) {
  time_t fileStart = nameEpoch(path.substring(path.lastIndexOf('/') + 1));
  File f = SD_MMC.open(path);
  if (!f) return false;
  size_t pos = 0, size = f.size();
  uint32_t ms0 = 0;
  long first = -1, end = -1;
  while (pos + 8 <= size) {
    uint32_t h[2];
    f.seek(pos);
    if (f.read((uint8_t *)h, 8) != 8 || pos + 8 + h[0] > size) break;  // foto cortada por apagon
    if (pos == 0) ms0 = h[1];
    time_t t = fileStart + (int32_t)(h[1] - ms0) / 1000;
    if (t > to) break;
    if (t >= from) {
      if (first < 0) first = pos;
      end = pos + 8 + h[0];
    }
    pos += 8 + h[0];
  }
  f.close();
  if (first < 0) return false;
  r = {path, (size_t)first, (size_t)(end - first)};
  return true;
}

int readCode(WiFiClientSecure &sc) {
  uint32_t t = millis();
  while (!sc.available() && sc.connected() && millis() - t < 8000) delay(1);
  int code = sc.readStringUntil('\n').substring(9, 12).toInt();  // "HTTP/1.1 200 OK"
  while (sc.available())  // salta cabeceras (la respuesta no trae cuerpo)
    if (sc.readStringUntil('\n').length() <= 1) break;
  if (code == 0) sc.stop();
  return code;
}

// Corre aparte: pregunta al servidor si alguien pidio la grabacion completa de un evento
// y sube desde la SD solo el tramo de ese evento.
// ponytail: si el tramo ya no esta en la SD (borrado) se ignora sin avisar a la app
void uploadTask(void *) {
  WiFiClientSecure secureUp;
  secureUp.setInsecure();
  String host = String(SERVER_URL).substring(8);
  for (;;) {
    delay(5000);
    if (WiFi.status() != WL_CONNECTED || !sdOk) continue;
    HTTPClient h;
    h.setReuse(false);
    h.begin(secureUp, String(SERVER_URL) + "/want");
    h.addHeader("X-Token", camToken);
    int wc = h.GET();
    if (wc == 401) {  // la borraron en la app: vuelve a pedir emparejamiento
      forgetToken();
      ESP.restart();
    }
    String want = wc == 200 ? h.getString() : "";  // "AAAAMMDD-HHMMSS_<segundos>"
    h.end();
    if (want.length() < 15) {
      secureUp.stop();  // sin pedido: libera la conexion (la memoria TLS es escasa)
      continue;
    }
    String start = want.substring(0, 15);
    int dur = want.length() > 16 ? want.substring(16).toInt() : 60;
    time_t t0 = nameEpoch(start), from = t0 - EV_PAD_PRE, to = t0 + dur + EV_PAD_POST;

    rotateReq = true;  // cierra el archivo actual por si el evento sigue ahi
    for (int i = 0; i < 30 && rotateReq; i++) delay(100);

    std::vector<String> names;
    File dir = SD_MMC.open("/rec");
    for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
      String n = f.name();
      time_t fs = nameEpoch(n);
      if (fs >= from - (time_t)SEGMENT_S - 10 && fs <= to) names.push_back(n);
    }
    dir.close();
    std::sort(names.begin(), names.end());
    std::vector<Range> ranges;
    size_t total = 0;
    for (auto &n : names) {
      Range r;
      if (scanRange("/rec/" + n, from, to, r)) {
        ranges.push_back(r);
        total += r.len;
      }
    }
    if (!total) continue;

    secureUp.stop();
    if (!secureUp.connect(host.c_str(), 443)) continue;
    secureUp.setNoDelay(true);
    secureUp.printf("POST /upload?name=%s HTTP/1.1\r\nHost: %s\r\nX-Token: %s\r\nContent-Length: %u\r\n\r\n",
                    start.c_str(), host.c_str(), camToken.c_str(), (unsigned)total);
    uint8_t *buf = (uint8_t *)malloc(16384);
    bool ok = buf != nullptr;
    for (auto &r : ranges) {
      File f = SD_MMC.open(r.path);
      f.seek(r.off);
      size_t left = r.len;
      while (ok && left) {
        size_t n = f.read(buf, min(left, (size_t)16384));
        if (!n || secureUp.write(buf, n) != n) ok = false;
        left -= n;
      }
      f.close();
    }
    free(buf);
    int code = ok ? readCode(secureUp) : -1;
    Serial.printf("Subida del evento %s (%u bytes): %d\n", start.c_str(), (unsigned)total, code);
    secureUp.stop();
  }
}

// ponytail: compara contra la foto anterior; una persona totalmente quieta deja de contar (la cubre HANG_MS)
const size_t W8 = 60 * 40 * 2;  // 480x320 reducido 8 veces, RGB565
uint8_t cur[W8], prev[W8];
bool havePrev = false;

float motionPercent(camera_fb_t *fb) {
  if (!jpg2rgb565_bounded(fb->buf, fb->len, cur, W8, JPG_SCALE_8X)) return 0;
  int changed = 0;
  if (havePrev)
    for (size_t i = 0; i < W8; i += 2)
      if (abs(cur[i] - prev[i]) + abs(cur[i + 1] - prev[i + 1]) > PIXEL_TH) changed++;
  memcpy(prev, cur, W8);
  bool had = havePrev;
  havePrev = true;
  return had ? changed * 100.0f / (W8 / 2) : 0;
}

struct Frame { uint8_t *buf; size_t len; uint32_t ms; };
Frame ring[PRE];
int head = 0;

// ---- Envio sin esperar: la tarea de red manda lo acumulado apenas termina el envio anterior ----
// Cada foto va como [largo u32][ms u32][jpeg]; si la red es lenta el lote crece solo, si es rapida va de a 1-2 fotos.
const size_t BATCH_CAP = 64000;  // ~6 fotos: lotes chicos = la cola se vacia y se controla de a poco
struct Batch { uint8_t *buf; size_t len; int n; bool live; bool hasSeq; uint32_t seq; int tries; };  // live = solo fotos para el video en vivo (no son un evento)
volatile bool watched = false;  // el servidor avisa que alguien esta mirando esta camara
Batch pending = {};
const int SEND_CONNS = 2;  // conexiones de subida en paralelo (cada TLS abierta ocupa ~40 KB; con 3 la RAM se agotaba en los eventos)
const int QN = 4;  // tope de atraso: ~4 lotes (poco mas de 1 s de video); lo mas viejo se tira  // lotes completos esperando turno (hasta ~1.6 MB de PSRAM): una red lenta atrasa el video en vez de perder fotos
Batch ready[QN];
int readyN = 0;
SemaphoreHandle_t mux;
uint32_t dropped = 0;

void enqueue(const uint8_t *jpg, size_t len, uint32_t ms, bool live = false) {
  if (len + 8 > BATCH_CAP) return;
  xSemaphoreTake(mux, portMAX_DELAY);
  // Si la subida no alcanza, la cola crece: se manda 1 de cada 2 (o 1 de cada 4) fotos, parejo, en vez de congelar y saltar.
  static uint32_t k = 0;
  int keepEvery = readyN >= 6 ? 4 : readyN >= 3 ? 2 : 1;
  if (k++ % keepEvery) {
    xSemaphoreGive(mux);
    return;
  }
  if (pending.buf && pending.len + 8 + len > BATCH_CAP) {  // lote lleno: a la cola; solo si la cola tambien se llena se tira lo mas viejo
    if (readyN == QN) {
      free(ready[0].buf);
      memmove(ready, ready + 1, sizeof(Batch) * (QN - 1));
      readyN--;
      dropped++;
    }
    ready[readyN++] = pending;
    pending = {};
  }
  if (!pending.buf) {
    pending.buf = (uint8_t *)ps_malloc(BATCH_CAP);
    pending.len = pending.n = 0;
    pending.live = live;
  }
  if (pending.buf) {
    uint32_t l = len;
    memcpy(pending.buf + pending.len, &l, 4);
    memcpy(pending.buf + pending.len + 4, &ms, 4);
    memcpy(pending.buf + pending.len + 8, jpg, len);
    pending.len += 8 + len;
    pending.live = pending.n ? (pending.live && live) : live;
    pending.n++;
  }
  xSemaphoreGive(mux);
}

uint32_t sendMs = 0, sendN = 0, sendFrames = 0;  // para el diagnostico

// Peticion HTTP a mano: HTTPClient manda el cuerpo en trozos de 1.4 KB y por TLS eso va muy lento.
uint32_t bootId, nextSeq = 0;  // el servidor reordena los lotes por (bootId, seq) porque van por varias conexiones a la vez

int postBatch(WiFiClientSecure &sc, const Batch &b, uint32_t seq) {
  String host = String(SERVER_URL).substring(8);  // quita "https://"
  if (!sc.connected()) {
    sc.stop();
    if (!sc.connect(host.c_str(), 443)) return -1;
    sc.setNoDelay(true);
  }
  sc.printf("POST /frames HTTP/1.1\r\nHost: %s\r\nX-Token: %s\r\nX-Boot: %u\r\nX-Seq: %u\r\nX-Now: %u\r\nX-Live: %u\r\nContent-Type: application/octet-stream\r\nContent-Length: %u\r\n\r\n",
            host.c_str(), camToken.c_str(), (unsigned)bootId, (unsigned)seq, (unsigned)millis(), (unsigned)b.live, (unsigned)b.len);
  if (sc.write(b.buf, b.len) != b.len) {
    sc.stop();
    return -2;
  }
  uint32_t t = millis();
  while (!sc.available() && sc.connected() && millis() - t < 8000) delay(1);
  String status = sc.readStringUntil('\n');  // "HTTP/1.1 200 OK"
  int code = status.substring(9, 12).toInt();
  while (sc.available()) {  // salta cabeceras (la respuesta no trae cuerpo)
    if (sc.readStringUntil('\n').length() <= 1) break;
  }
  if (code == 0) sc.stop();
  return code;
}

void sendTask(void *) {
  WiFiClientSecure sc;
  sc.setInsecure();
  for (;;) {
    xSemaphoreTake(mux, portMAX_DELAY);
    Batch b;
    if (readyN) {  // primero los lotes llenos, del mas viejo al mas nuevo
      b = ready[0];
      memmove(ready, ready + 1, sizeof(Batch) * (QN - 1));
      readyN--;
    } else {
      b = pending;
      pending = {};
    }
    if (b.buf && !b.hasSeq) {  // el numero se asigna una sola vez: si el envio falla y se reintenta, no deja un hueco
      b.seq = nextSeq++;
      b.hasSeq = true;
    }
    xSemaphoreGive(mux);
    if (!b.buf) {
      delay(5);
      continue;
    }
    uint32_t t = millis();
    int code = postBatch(sc, b, b.seq);
    sendMs += millis() - t;
    sendN++;
    if (code == 200) {
      sendFrames += b.n;
      free(b.buf);
      continue;
    }
    Serial.printf("Fallo al enviar: %d (intento %d)\n", code, b.tries + 1);
    bool requeued = false;
    if (++b.tries < 3) {  // se reintenta al frente de la cola en vez de perder las fotos
      xSemaphoreTake(mux, portMAX_DELAY);
      if (readyN < QN) {
        memmove(ready + 1, ready, sizeof(Batch) * readyN);
        ready[0] = b;
        readyN++;
        requeued = true;
      }
      xSemaphoreGive(mux);
    }
    if (!requeued) {
      free(b.buf);
      dropped++;
    }
    delay(300);
  }
}

void remember(camera_fb_t *fb, uint32_t ms) {
  Frame &f = ring[head];
  free(f.buf);
  f.buf = (uint8_t *)ps_malloc(fb->len);
  if (f.buf) memcpy(f.buf, fb->buf, fb->len);
  f.len = f.buf ? fb->len : 0;
  f.ms = ms;
  head = (head + 1) % PRE;
}

void flushRing() {
  for (int i = 0; i < PRE; i++) {
    Frame &f = ring[(head + i) % PRE];
    if (f.buf) enqueue(f.buf, f.len, f.ms);
    free(f.buf);
    f.buf = nullptr;
  }
}

uint32_t lastMotion = 0;
bool active = false;

// ---- Video directo en la red local (puerto 81): la app lo usa si esta en el mismo WiFi; sin internet de por medio ----
// ponytail: sirve a un espectador a la vez y por HTTP plano (red local); la clave por arranque evita que cualquiera en la red lo vea
WiFiServer lanServer(81);
String viewKey;
const size_t LAN_CAP = 80000;
uint8_t *lanBuf = nullptr;
size_t lanLen = 0;
uint32_t lanSeq = 0;
volatile bool lanWatching = false;
SemaphoreHandle_t lanMux;

void lanPublish(const camera_fb_t *fb) {  // la llama loop() con cada foto; solo copia si alguien esta mirando
  if (!lanWatching || fb->len > LAN_CAP) return;
  xSemaphoreTake(lanMux, portMAX_DELAY);
  memcpy(lanBuf, fb->buf, fb->len);
  lanLen = fb->len;
  lanSeq++;
  xSemaphoreGive(lanMux);
}

void lanTask(void *) {
  uint8_t *out = (uint8_t *)ps_malloc(LAN_CAP + 128);  // cabecera + foto + cierre en un solo envio
  lanServer.begin();
  for (;;) {
    WiFiClient c = lanServer.accept();
    if (!c) {
      delay(50);
      continue;
    }
    c.setNoDelay(true);
    c.setTimeout(3);
    String req;
    for (uint32_t t = millis(); millis() - t < 2000 && c.connected() && !req.endsWith("\r\n\r\n") && req.length() < 400;) {
      while (c.available() && !req.endsWith("\r\n\r\n")) req += (char)c.read();
      delay(5);
    }
    if (!req.startsWith("GET /stream") || req.indexOf("key=" + viewKey) < 0) {
      c.print("HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
      c.stop();
      continue;
    }
    c.print("HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=frame\r\nCache-Control: no-store\r\nConnection: close\r\n\r\n");
    lanWatching = true;
    uint32_t seen = lanSeq, lastFrame = millis();
    while (c.connected() && millis() - lastFrame < 10000) {
      size_t n = 0, h = 0;
      xSemaphoreTake(lanMux, portMAX_DELAY);
      if (lanSeq != seen) {  // siempre la foto mas reciente: si el telefono va lento se saltan fotos, no se acumula atraso
        h = snprintf((char *)out, 128, "--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n", (unsigned)lanLen);
        memcpy(out + h, lanBuf, lanLen);
        n = lanLen;
        seen = lanSeq;
      }
      xSemaphoreGive(lanMux);
      if (!n) {
        delay(2);
        continue;
      }
      lastFrame = millis();
      memcpy(out + h + n, "\r\n", 2);
      if (c.write(out, h + n + 2) != h + n + 2) break;
    }
    lanWatching = false;
    c.stop();
  }
}

// Una sola tarea de consultas al servidor: cada 5 s pregunta si alguien esta mirando esta camara por el servidor (si si,
// sube fotos aunque no haya movimiento) y cada 20 s le dice en que IP local esta y con que clave se ve.
// Cierra la conexion tras cada consulta: una conexion TLS abierta ocupa ~40 KB y la memoria de la camara no da para mas.
void pollTask(void *) {
  WiFiClientSecure sc;
  sc.setInsecure();
  delay(3000);
  for (uint32_t n = 0;; n++) {
    if (WiFi.status() == WL_CONNECTED) {
      HTTPClient h;
      h.setReuse(false);
      h.begin(sc, String(SERVER_URL) + "/watch");
      h.addHeader("X-Token", camToken);
      int code = h.GET();
      if (code == 200) watched = h.getString() == "1";
      h.end();
      sc.stop();
      if (n % 4 == 0) {
        HTTPClient i;
        i.setReuse(false);
        i.begin(sc, String(SERVER_URL) + "/cam/info");
        i.addHeader("X-Token", camToken);
        i.addHeader("Content-Type", "text/plain");
        int c = i.POST("ip=" + WiFi.localIP().toString() + "&key=" + viewKey);
        i.end();
        sc.stop();
        static int lastCode = 0;
        if (c != lastCode) {  // solo cuando cambia: 200 = el servidor ya tiene la direccion local; 401 = servidor sin actualizar
          Serial.printf("Aviso de IP local al servidor: %d\n", c);
          lastCode = c;
        }
      }
    }
    delay(5000);
  }
}

// ---- Consola por el monitor serial (115200): help, status, code, reset ----
bool pairing = false;      // true mientras espera que la app reclame el codigo
bool wantNewCode = false;  // "code" pide otro codigo sin esperar a que venza el actual

void handleSerial() {
  static String line;
  while (Serial.available()) {
    char c = Serial.read();
    if (c != '\n' && c != '\r') {
      if (line.length() < 40) line += c;
      continue;
    }
    line.trim();
    line.toLowerCase();
    if (line == "reset") {
      forgetToken();
      Serial.println("Codigo borrado. Reiniciando: mostrara un codigo nuevo...");
      delay(300);
      ESP.restart();
    } else if (line == "code") {
      if (pairing) {
        wantNewCode = true;
        Serial.println("Pidiendo un codigo nuevo...");
      } else {
        Serial.println("Esta camara ya esta emparejada. Escribe 'reset' para soltarla y sacar un codigo nuevo.");
      }
    } else if (line == "status") {
      Serial.printf("WiFi: %s | Servidor: %s | Emparejada: %s\n", WiFi.status() == WL_CONNECTED ? "conectado" : "sin conexion",
                    SERVER_URL, camToken.isEmpty() ? "no (esperando codigo)" : "si");
      Serial.printf("Video local: http://%s:81/stream?key=%s\n", WiFi.localIP().toString().c_str(), viewKey.c_str());
    } else if (line.length()) {
      Serial.println("Comandos: status | code (codigo nuevo, solo sin emparejar) | reset (borra el emparejamiento y reinicia)");
    }
    line = "";
  }
}

// Sin token guardado: pide un codigo al servidor, lo muestra por serial y espera a que la app lo reclame.
void pairCamera() {
  WiFiClientSecure sc;
  sc.setInsecure();
  while (WiFi.status() != WL_CONNECTED) delay(500);
  pairing = true;
  for (;;) {
    wantNewCode = false;
    HTTPClient h;
    h.begin(sc, String(SERVER_URL) + "/pair/start");
    String code = h.POST("") == 200 ? h.getString() : "";
    h.end();
    if (code.length() != 8) {
      delay(5000);
      continue;
    }
    Serial.printf("\n=== CODIGO DE EMPAREJAMIENTO: %s  (escribelo en la app, vale 10 min) ===\n", code.c_str());
    Serial.println("(comandos: code = otro codigo, status, reset)");
    for (int i = 0; i < 200 && !wantNewCode; i++) {
      for (int j = 0; j < 30 && !wantNewCode; j++) {  // 3 s, atendiendo la consola
        delay(100);
        handleSerial();
      }
      if (wantNewCode) break;
      HTTPClient p;
      p.begin(sc, String(SERVER_URL) + "/pair/poll?code=" + code);
      int r = p.GET();
      String body = r == 200 ? p.getString() : "";
      p.end();
      if (body.length() > 10) {
        camToken = body;
        Preferences pr;
        pr.begin("cam", false);
        pr.putString("token", camToken);
        pr.end();
        Serial.println("Camara emparejada");
        pairing = false;
        return;
      }
      if (r == 404) break;  // vencio: pide otro codigo
    }
  }
}

void setup() {
  Serial.begin(115200);

  camera_config_t cfg = {};
  cfg.pin_pwdn = -1;
  cfg.pin_reset = -1;
  cfg.pin_xclk = 15;
  cfg.pin_sccb_sda = 4;
  cfg.pin_sccb_scl = 5;
  cfg.pin_d7 = 16;
  cfg.pin_d6 = 17;
  cfg.pin_d5 = 18;
  cfg.pin_d4 = 12;
  cfg.pin_d3 = 10;
  cfg.pin_d2 = 8;
  cfg.pin_d1 = 9;
  cfg.pin_d0 = 11;
  cfg.pin_vsync = 6;
  cfg.pin_href = 7;
  cfg.pin_pclk = 13;
  cfg.xclk_freq_hz = 20000000;
  cfg.ledc_timer = LEDC_TIMER_0;
  cfg.ledc_channel = LEDC_CHANNEL_0;
  cfg.pixel_format = PIXFORMAT_JPEG;
  cfg.frame_size = FRAMESIZE_QVGA;  // 320x240: mucho menos que subir
  cfg.jpeg_quality = 16;           // menor = mejor calidad
  cfg.fb_count = 2;
  cfg.fb_location = CAMERA_FB_IN_PSRAM;
  cfg.grab_mode = CAMERA_GRAB_LATEST;

  esp_err_t err = esp_camera_init(&cfg);
  if (err != ESP_OK) {
    while (true) {
      Serial.printf("Error de camara: 0x%x\n", err);
      delay(2000);
    }
  }

  SD_MMC.setPins(39, 38, 40);  // CLK, CMD, D0
  sdOk = SD_MMC.begin("/sdcard", true);
  if (sdOk) SD_MMC.mkdir("/rec");
  else Serial.println("SD no encontrada: no hay grabacion completa, solo los eventos");

  setenv("TZ", "UTC0", 1);
  tzset();
  WiFi.setSleep(false);  // sin ahorro de energia: mas velocidad y menos retardo
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  WiFi.setTxPower(WIFI_POWER_19_5dBm);
  Preferences pr;
  pr.begin("cam", true);
  camToken = pr.getString("token", "");
  pr.end();
  if (camToken.isEmpty()) pairCamera();
  configTime(0, 0, "pool.ntp.org");
  mux = xSemaphoreCreateMutex();
  bootId = esp_random();
  char k[17];
  snprintf(k, sizeof k, "%08x%08x", (unsigned)esp_random(), (unsigned)esp_random());
  viewKey = k;
  lanMux = xSemaphoreCreateMutex();
  lanBuf = (uint8_t *)ps_malloc(LAN_CAP);
  xTaskCreatePinnedToCore(lanTask, "lan", 8192, nullptr, 1, nullptr, 0);
  xTaskCreatePinnedToCore(pollTask, "poll", 16384, nullptr, 1, nullptr, 0);
  // ponytail: una conexion TLS sola sube ~65 KB/s (ventana TCP chica / latencia); 2 en paralelo la duplican sin agotar la RAM
  for (int i = 0; i < SEND_CONNS; i++) xTaskCreatePinnedToCore(sendTask, "send", 16384, nullptr, 1, nullptr, 0);
  xTaskCreatePinnedToCore(uploadTask, "upload", 16384, nullptr, 1, nullptr, 0);
}

void loop() {
  handleSerial();
  if (WiFi.status() != WL_CONNECTED) {
    Serial.printf("Conectando a '%s'...\n", WIFI_SSID);
    delay(1000);
    return;
  }

  uint32_t start = millis();
  camera_fb_t *fb = esp_camera_fb_get();
  if (!fb) {
    delay(100);
    return;
  }

  lanPublish(fb);
  record(fb, start);
  float pct = motionPercent(fb);
  if (pct > MOTION_PCT) lastMotion = start;
  // al servidor solo suben los eventos; la grabacion continua queda en la SD
  bool nowActive = lastMotion && start - lastMotion < HANG_MS;
  if (pct > 0.5) Serial.printf("movimiento %.1f%%\n", pct);  // para ajustar MOTION_PCT

  if (nowActive) {
    if (!active) {
      Serial.println("Evento: grabando");
      flushRing();
    }
    static uint32_t n = 0;
    if (n++ % UPLOAD_EVERY == 0) enqueue(fb->buf, fb->len, start);
  } else {
    remember(fb, start);
    static uint32_t m = 0;  // sin movimiento pero alguien mirando: fotos solo para el video en vivo
    if (watched && m++ % UPLOAD_EVERY == 0) enqueue(fb->buf, fb->len, start, true);
  }
  active = nowActive;
  esp_camera_fb_return(fb);

  static uint32_t statT = 0, statN = 0, statSend = 0;
  statN++;
  statSend += millis() - start;
  if (millis() - statT > 5000) {
    Serial.printf("[señal %d dBm | captura %.1f fps | envio: %lu ms por POST, %.1f fotos por POST | lotes perdidos %lu | memoria libre %u KB (minima %u, bloque %u)]\n",
                  WiFi.RSSI(), statN * 1000.0f / (millis() - statT), sendN ? sendMs / sendN : 0, sendN ? (float)sendFrames / sendN : 0, dropped,
                  (unsigned)(ESP.getFreeHeap() / 1024), (unsigned)(ESP.getMinFreeHeap() / 1024), (unsigned)(ESP.getMaxAllocHeap() / 1024));
    sendMs = sendN = sendFrames = 0;
    statT = millis(); statN = statSend = 0;
  }
  uint32_t spent = millis() - start;
  if (spent < FRAME_MS) delay(FRAME_MS - spent);
}
