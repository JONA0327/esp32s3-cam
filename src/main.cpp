#include <Arduino.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <WiFiClientSecure.h>
#include "esp_camera.h"
#include "img_converters.h"
#include <SD_MMC.h>
#include <time.h>
#include "secrets.h"  // WIFI_SSID, WIFI_PASS, SERVER_URL, CAM_TOKEN

const uint32_t FRAME_MS = 66;       // objetivo 15 fotos por segundo (si la red no alcanza, va mas lento)
const uint32_t HANG_MS = 20000;     // sigue enviando tantos ms despues del ultimo movimiento
const int PRE = 10;                 // fotos guardadas ANTES del movimiento (10 = 2 s)
const int PIXEL_TH = 40;            // cuanto debe cambiar un pixel para contar
const float MOTION_PCT = 2.0;       // % de pixeles cambiados que cuenta como movimiento

// ponytail: setInsecure cifra pero no valida el certificado; incrustar la CA raiz de Let's Encrypt si hace falta

// ---- Grabacion continua en la SD: /rec/AAAAMMDD-HHMMSS_<fps*10>.mjpeg (hora UTC) ----
const uint32_t SEGMENT_S = 300;  // segundos por archivo
const float SD_FULL = 0.9;       // al pasar de este uso, borra los archivos mas viejos
bool sdOk = false;
File rec;
char recName[16];
time_t recStart;
uint32_t recFrames, recMs0, recMs1, lastFlush;
volatile bool rotateReq = false;

void closeRec() {
  if (!rec) return;
  rec.close();
  float fps = (recFrames > 1 && recMs1 > recMs0) ? (recFrames - 1) * 1000.0f / (recMs1 - recMs0) : 5;
  char from[48], to[48];
  snprintf(from, sizeof from, "/rec/%s.mjpeg", recName);
  snprintf(to, sizeof to, "/rec/%s_%d.mjpeg", recName, (int)(fps * 10 + 0.5));
  SD_MMC.rename(from, to);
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
    recFrames = 0;
    recMs0 = ms;
  }
  rec.write(fb->buf, fb->len);
  recFrames++;
  recMs1 = ms;
  if (ms - lastFlush > 1000) {
    rec.flush();
    lastFlush = ms;
  }
}

// archivo mas reciente cuyo inicio es <= want ("AAAAMMDD-HHMMSS")
String findRec(const String &want) {
  File dir = SD_MMC.open("/rec");
  String best;
  for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
    String n = f.name();
    if (n.substring(0, 15) <= want && n > best) best = n;
  }
  dir.close();
  return best;
}

// Corre aparte: pregunta al servidor si alguien pidio la grabacion completa y la sube desde la SD.
// ponytail: si el pedido no existe en la SD (ya borrado) se ignora sin avisar a la app
void uploadTask(void *) {
  WiFiClientSecure secureUp;
  secureUp.setInsecure();
  for (;;) {
    delay(5000);
    if (WiFi.status() != WL_CONNECTED || !sdOk) continue;
    HTTPClient h;
    h.begin(secureUp, String(SERVER_URL) + "/want");
    h.addHeader("X-Token", CAM_TOKEN);
    String want = h.GET() == 200 ? h.getString() : "";
    h.end();
    if (want.length() != 15) continue;

    rotateReq = true;  // cierra el archivo actual por si es el pedido
    for (int i = 0; i < 30 && rotateReq; i++) delay(100);
    String name = findRec(want);
    if (name.isEmpty()) continue;
    File f = SD_MMC.open("/rec/" + name);
    int us = name.indexOf('_');
    HTTPClient up;
    up.setTimeout(60000);
    up.begin(secureUp, String(SERVER_URL) + "/upload?name=" + name.substring(0, 15));
    up.addHeader("X-Token", CAM_TOKEN);
    up.addHeader("X-Fps10", String(us > 0 ? name.substring(us + 1).toInt() : 50));
    int code = up.sendRequest("POST", &f, f.size());
    Serial.printf("Subida de %s: %d\n", name.c_str(), code);
    up.end();
    f.close();
  }
}

// ponytail: compara contra la foto anterior; una persona totalmente quieta deja de contar (la cubre HANG_MS)
const size_t W8 = 80 * 60 * 2;  // 640x480 reducido 8 veces, RGB565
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

// ---- Envio en lotes: la captura no espera la respuesta del servidor ----
// Cada foto va como [largo u32][ms u32][jpeg]; un lote = varias fotos en un solo POST /frames
const size_t BATCH_CAP = 160000;
const int BATCH_N = 6;
const uint32_t BATCH_MS = 400;
struct Batch { uint8_t *buf; size_t len; int n; uint32_t t0; };
Batch batch = {};
QueueHandle_t batchQ;
uint32_t dropped = 0;

void flushBatch() {
  if (!batch.buf) return;
  if (xQueueSend(batchQ, &batch, 0) != pdTRUE) {  // la red no alcanza: se pierde el lote
    free(batch.buf);
    dropped++;
  }
  batch = {};
}

void enqueue(const uint8_t *jpg, size_t len, uint32_t ms) {
  if (len + 8 > BATCH_CAP) return;
  if (batch.buf && batch.len + 8 + len > BATCH_CAP) flushBatch();
  if (!batch.buf) {
    batch.buf = (uint8_t *)ps_malloc(BATCH_CAP);
    if (!batch.buf) return;
    batch.t0 = millis();
  }
  uint32_t l = len;
  memcpy(batch.buf + batch.len, &l, 4);
  memcpy(batch.buf + batch.len + 4, &ms, 4);
  memcpy(batch.buf + batch.len + 8, jpg, len);
  batch.len += 8 + len;
  if (++batch.n >= BATCH_N || millis() - batch.t0 >= BATCH_MS) flushBatch();
}

void sendTask(void *) {
  WiFiClientSecure sc;
  sc.setInsecure();
  HTTPClient hs;
  hs.setReuse(true);
  Batch b;
  for (;;) {
    xQueueReceive(batchQ, &b, portMAX_DELAY);
    hs.begin(sc, String(SERVER_URL) + "/frames");
    hs.addHeader("Content-Type", "application/octet-stream");
    hs.addHeader("X-Token", CAM_TOKEN);
    int code = hs.POST(b.buf, b.len);
    hs.end();
    free(b.buf);
    if (code != 200) {
      Serial.printf("Fallo al enviar: %d\n", code);
      delay(1000);
    }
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
  cfg.frame_size = FRAMESIZE_VGA;  // 640x480
  cfg.jpeg_quality = 12;           // menor = mejor calidad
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
  else Serial.println("SD no encontrada: se graban solo los eventos en el servidor");

  WiFi.begin(WIFI_SSID, WIFI_PASS);
  configTime(0, 0, "pool.ntp.org");
  batchQ = xQueueCreate(3, sizeof(Batch));
  xTaskCreatePinnedToCore(sendTask, "send", 16384, nullptr, 1, nullptr, 0);
  xTaskCreatePinnedToCore(uploadTask, "upload", 16384, nullptr, 1, nullptr, 0);
}

void loop() {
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

  record(fb, start);
  float pct = motionPercent(fb);
  if (pct > MOTION_PCT) lastMotion = start;
  // sin SD no hay otro respaldo: se sube todo, sin esperar movimiento
  bool nowActive = !sdOk || (lastMotion && start - lastMotion < HANG_MS);
  if (pct > 0.5) Serial.printf("movimiento %.1f%%\n", pct);  // para ajustar MOTION_PCT

  if (nowActive) {
    if (!active) {
      Serial.println("Evento: grabando");
      flushRing();
    }
    enqueue(fb->buf, fb->len, start);
  } else {
    flushBatch();  // manda lo que quede del evento
    remember(fb, start);
  }
  active = nowActive;
  esp_camera_fb_return(fb);

  static uint32_t statT = 0, statN = 0, statSend = 0;
  statN++;
  statSend += millis() - start;
  if (millis() - statT > 5000) {
    Serial.printf("[fps %.1f, %lu ms por ciclo, lotes perdidos %lu]\n", statN * 1000.0f / (millis() - statT), statSend / statN, dropped);
    statT = millis(); statN = statSend = 0;
  }
  uint32_t spent = millis() - start;
  if (spent < FRAME_MS) delay(FRAME_MS - spent);
}
