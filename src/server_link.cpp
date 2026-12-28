#include "server_link.h"

#include <atomic>
#include <esp_heap_caps.h>
#include <freertos/stream_buffer.h>
#ifndef WOKWI_SIM
#include <ESPmDNS.h>
#include <Preferences.h>
#include <WiFi.h>
#include "talk_client.h"
#endif

enum class Job : uint8_t { NONE, TALK, CLEAR };

// Один буфер в обидва боки: під час запису loop() пише, а задача читає; під час відповіді навпаки.
static StreamBufferHandle_t audioBuf = nullptr;
static size_t audioBufBytes = 0;
static const size_t MAX_BUF_BYTES = 64 * 1024;   // ~2 с звуку

static std::atomic<Link> link_{Link::NO_CONFIG};
static std::atomic<Talk> talk_{Talk::IDLE};
static std::atomic<Job> job{Job::NONE};           // NONE — задача вільна й буфера не чіпає
static std::atomic<bool> recordingDone{false};
static std::atomic<bool> cancelRequested{false};
static char errorText[24] = "";                   // записується до Talk::FAILED, читається після

static bool cancelled() { return cancelRequested; }

static void fail(const char *text) {
  strlcpy(errorText, text, sizeof(errorText));
  talk_ = Talk::FAILED;
}

// Кладе відповідь у буфер. Під час паузи він повний: чекаємо, а TCP тим часом притримує сервер.
static bool storeReply(const uint8_t *data, size_t len) {
  while (len > 0) {
    if (cancelled()) return false;
    size_t n = xStreamBufferSend(audioBuf, data, len, pdMS_TO_TICKS(50));
    data += n;
    len -= n;
  }
  return true;
}

#ifdef WOKWI_SIM
#include "sim_net.h"   // у симуляторі немає доступу до сервера на Mac
#else

static const int CONNECT_MS = 1500;
static const int REPLY_MS = 35000;    // сервер сам здається через 30 с і пояснює чому
static const int STREAM_MS = 10000;   // пауза посеред відповіді
static const unsigned long RETRY_MS = 5000;

// ================== Налаштування (NVS) ==================
// Зберігаються у flash, а не в коді: зміна WiFi чи адреси не потребує перепрошивки.
struct Config {
  String ssid, pass, host, ip, token;
  uint16_t port;
};
static Config cfg;
static Preferences prefs;
static uint32_t serverAddr = 0;

static void loadConfig() {
  prefs.begin("assistant", false);
  cfg.ssid = prefs.getString("ssid", "");
  cfg.pass = prefs.getString("pass", "");
  cfg.host = prefs.getString("host", "");
  cfg.ip = prefs.getString("ip", "");
  cfg.token = prefs.getString("token", "");
  cfg.port = prefs.getUShort("port", 8010);
}

static bool configured() {
  return cfg.ssid.length() && cfg.token.length() && (cfg.host.length() || cfg.ip.length());
}

static void printHelp() {
  Serial.println("Команди (після змін введи restart):\n"
                 "  ssid <назва WiFi, лише 2.4 ГГц>\n"
                 "  pass <пароль WiFi>\n"
                 "  host <ім'я Mac: scutil --get LocalHostName>\n"
                 "  token <DEVICE_TOKEN із server/.env>\n"
                 "  ip <запасна адреса Mac>   port <порт, типово 8010>\n"
                 "  show — налаштування       restart — перезапуск");
}

static void printConfig() {
  // З flash, а не з cfg: інакше щойно введені значення до restart виглядали б незбереженими.
  // Секретів не показуємо: вивід Serial часто копіюють, коли просять допомоги
  auto shown = [](const char *key) { return prefs.getString(key, "-"); };
  auto isSet = [](const char *key) { return prefs.getString(key, "").length() ? "задано" : "-"; };
  Serial.printf("ssid: %s\npass: %s\nhost: %s\nip: %s\nport: %u\ntoken: %s\n",
                shown("ssid").c_str(), isSet("pass"), shown("host").c_str(), shown("ip").c_str(),
                prefs.getUShort("port", 8010), isSet("token"));
}

static void runCommand(String line) {
  line.trim();
  if (line.isEmpty()) return;
  int space = line.indexOf(' ');
  String name = space < 0 ? line : line.substring(0, space);
  String value = space < 0 ? "" : line.substring(space + 1);
  value.trim();
  name.toLowerCase();

  if (name == "show") return printConfig();
  if (name == "restart") ESP.restart();
  if (name == "host" && value.endsWith(".local")) value.remove(value.length() - 6);
  IPAddress parsed;
  if (name == "ip" && value.length() && !parsed.fromString(value)) {
    Serial.println("Неправильна адреса, приклад: ip 192.168.1.20");
    return;
  }
  if (name == "port") {
    long port = value.toInt();
    if (port < 1 || port > 65535) {
      Serial.println("Порт — число від 1 до 65535");
      return;
    }
    prefs.putUShort("port", port);
  } else if (name == "ssid" || name == "pass" || name == "host" || name == "ip" || name == "token") {
    prefs.putString(name.c_str(), value);
  } else {
    return printHelp();
  }
  // У cfg не пишемо: його тим часом читає мережева задача. Нові значення діють після restart.
  Serial.printf("%s збережено. Коли закінчиш, введи restart\n", name.c_str());
}

void netSerial() {
  static String line;
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\r' || c == '\n') {
      if (line.length()) Serial.println();
      runCommand(line);
      line = "";
    } else if (c == 8 || c == 127) {
      if (line.length()) {
        line.remove(line.length() - 1);
        Serial.print("\b \b");
      }
    } else if ((uint8_t)c >= 32 && line.length() < 200) {
      // Монітор PlatformIO не показує введеного, тож повертаємо символи самі, а секрети ховаємо
      bool secret = line.startsWith("pass ") || line.startsWith("token ");
      line += c;
      Serial.print(secret ? '*' : c);
    }
  }
}

// ================== Пошук сервера ==================
static bool healthy(uint32_t addr) {
  TalkClient http(cancelled);
  return addr && http.open(addr, cfg.port, CONNECT_MS) && http.request("GET", "/health", "-") &&
         http.readStatus(3000) == 200;
}

// Спершу за іменем: IP від роутера може змінитися. Збережена адреса — запасний шлях,
// бо деякі роутери блокують mDNS.
static bool findServer() {
  if (cfg.host.length()) {
    uint32_t addr = MDNS.queryHost(cfg.host.c_str(), 3000);
    if (healthy(addr)) {
      serverAddr = addr;
      String ip = IPAddress(addr).toString();
      if (ip != cfg.ip) {   // flash зношується, тож пишемо лише зміни
        cfg.ip = ip;
        prefs.putString("ip", ip);
      }
      Serial.printf("Сервер знайдено за іменем: %s:%u\n", ip.c_str(), cfg.port);
      return true;
    }
  }
  IPAddress saved;
  if (saved.fromString(cfg.ip) && healthy(saved)) {
    serverAddr = saved;
    Serial.printf("Сервер знайдено за збереженою адресою: %s:%u\n", cfg.ip.c_str(), cfg.port);
    return true;
  }
  Serial.println("Сервер не знайдено. Чи працює Docker на Mac і чи це та сама WiFi?");
  return false;
}

static void keepLink() {
  static bool mdnsStarted = false;
  static unsigned long triedAt = 0;
  if (!configured()) return;
  if (WiFi.status() != WL_CONNECTED) {
    if (link_ != Link::NO_WIFI) Serial.println("WiFi втрачено, перепідключаюся…");
    link_ = Link::NO_WIFI;
    triedAt = 0;
    return;
  }
  if (link_ == Link::READY) return;
  if (link_ == Link::NO_WIFI) Serial.printf("WiFi підключено, IP %s\n", WiFi.localIP().toString().c_str());
  link_ = Link::NO_SERVER;
  if (triedAt && millis() - triedAt < RETRY_MS) return;
  if (!mdnsStarted) mdnsStarted = MDNS.begin("esp32-assistant");
  if (findServer()) link_ = Link::READY;
  triedAt = millis();
}

// ================== Запити ==================
static const char *explain(const char *code) {
  // Не довше за 21 символ: стільки вміщає рядок OLED
  if (!strcmp(code, "no_speech")) return "Didn't hear you";
  if (!strcmp(code, "unauthorized")) return "Wrong token";
  if (!strcmp(code, "rate_limited")) return "Gemini limit, wait";
  if (!strcmp(code, "llm_failed")) return "Gemini error";
  if (!strcmp(code, "tts_failed")) return "Voice error";
  if (!strcmp(code, "timeout")) return "Server timeout";
  return code[0] ? code : "Server error";
}

static void failWithReply(TalkClient &http, int status) {
  char code[24] = "";
  if (status) http.readError(code, sizeof(code), 3000);
  Serial.printf("Помилка: HTTP %d %s\n", status, code);
  fail(status ? explain(code) : "No answer");
}

static void lostServer() {
  if (cancelled()) return;   // з'єднання перервали ми самі, сервер ні до чого
  // Mac міг отримати іншу адресу: шукаємо його заново у фоні
  link_ = Link::NO_SERVER;
  fail("Server not found");
}

static void runTalk() {
  static uint8_t buf[1024];
  TalkClient http(cancelled);
  if (!http.open(serverAddr, cfg.port, CONNECT_MS)) return lostServer();

  bool sent = http.beginTalk(cfg.token.c_str());
  while (sent) {
    bool last = recordingDone;   // прочитати ДО буфера, інакше можна загубити останній шматок
    size_t n = xStreamBufferReceive(audioBuf, buf, sizeof(buf), pdMS_TO_TICKS(20));
    if (cancelled()) return;
    if (n) sent = http.sendAudio(buf, n);
    else if (last) break;
  }
  if (sent) sent = http.endTalk();
  // Навіть якщо надіслати не вдалося, читаємо відповідь: сервер міг відмовити достроково (401)
  unsigned long askedAt = millis();
  // Доки користувач говорить, буфером користується loop(), тож відповідь у нього не кладемо
  int status = http.readStatus(sent ? REPLY_MS : 1000);
  if (cancelled()) return;
  if (status != 200) return failWithReply(http, status);

  talk_ = Talk::RECEIVING;
  bool first = true;
  int n;
  while ((n = http.readBody(buf, sizeof(buf), STREAM_MS)) > 0) {
    if (first) Serial.printf("Перший звук через %lu мс\n", millis() - askedAt);
    first = false;
    if (!storeReply(buf, n)) return;
  }
  if (n < 0) fail("Connection lost");
  else talk_ = Talk::DONE;
}

static void runClear() {
  TalkClient http(cancelled);
  if (!http.open(serverAddr, cfg.port, CONNECT_MS)) return lostServer();
  int status = http.request("DELETE", "/v1/session", cfg.token.c_str()) ? http.readStatus(5000) : 0;
  if (status == 204) talk_ = Talk::DONE;
  else failWithReply(http, status);
}

static void netTask(void *) {
  for (;;) {
    Job now = job;
    if (now == Job::NONE) {
      keepLink();
      vTaskDelay(pdMS_TO_TICKS(10));
      continue;
    }
    if (now == Job::TALK) runTalk();
    else runClear();
    job = Job::NONE;   // останнім: після цього буфером володіє loop()
  }
}

void netSetup() {
  loadConfig();
  if (!configured()) {
    Serial.println("Налаштування ще не заповнено.");
    printConfig();
    printHelp();
  } else {
    link_ = Link::NO_WIFI;
  }
  WiFi.persistent(false);   // пароль уже лежить у наших налаштуваннях
  WiFi.mode(WIFI_STA);
  WiFi.setAutoReconnect(true);
  if (cfg.ssid.length()) WiFi.begin(cfg.ssid.c_str(), cfg.pass.c_str());
  WiFi.setSleep(false);     // сон радіо додає затримку до 100+ мс на пакет
}
#endif

// ================== Спільне для плати й симулятора ==================
void netStart() {
  // Половина найбільшого блока: решта потрібна WiFi і TCP, вони беруть пам'ять під час роботи
  audioBufBytes = heap_caps_get_largest_free_block(MALLOC_CAP_8BIT) / 2;
  if (audioBufBytes > MAX_BUF_BYTES) audioBufBytes = MAX_BUF_BYTES;
  audioBufBytes &= ~(size_t)1;
  audioBuf = xStreamBufferCreate(audioBufBytes, 1);
  if (!audioBuf || xTaskCreatePinnedToCore(netTask, "net", 8192, nullptr, 1, nullptr, 0) != pdPASS) {
    Serial.println("Не вистачило пам'яті для звуку й мережі!");
    while (true) delay(1000);
  }
  Serial.printf("Буфер звуку: %.1f с, вільно RAM: %u КБ\n", audioBufBytes / 32000.0f,
                (unsigned)(ESP.getFreeHeap() / 1024));
}

Link netLink() { return link_; }
Talk netTalk() { return talk_; }
const char *netError() { return errorText; }

static bool startJob(Job kind, Talk phase) {
  if (link_ != Link::READY) return false;
  netCancel();
  recordingDone = false;
  talk_ = phase;
  job = kind;
  return true;
}

bool netBegin() { return startJob(Job::TALK, Talk::SENDING); }
bool netClearHistory() { return startJob(Job::CLEAR, Talk::WAITING); }

bool netPushAudio(const int16_t *samples, size_t n) {
  size_t bytes = n * sizeof(int16_t);
  if (xStreamBufferSpacesAvailable(audioBuf) < bytes) return false;
  xStreamBufferSend(audioBuf, samples, bytes, 0);
  return true;
}

void netEndAudio() {
  // Лише якщо задача ще надсилає: інакше стерли б її помилку
  Talk expected = Talk::SENDING;
  talk_.compare_exchange_strong(expected, Talk::WAITING);
  recordingDone = true;
}

void netCancel() {
  cancelRequested = true;
  while (job != Job::NONE) delay(2);
  cancelRequested = false;
  xStreamBufferReset(audioBuf);
  talk_ = Talk::IDLE;
}

// З мережі може прийти непарна кількість байтів: половину відліку лишаємо до наступного разу
size_t netAudioReady() { return xStreamBufferBytesAvailable(audioBuf) / sizeof(int16_t); }

size_t netPopAudio(int16_t *samples, size_t n) {
  size_t ready = netAudioReady();
  if (n > ready) n = ready;
  return n ? xStreamBufferReceive(audioBuf, samples, n * sizeof(int16_t), 0) / sizeof(int16_t) : 0;
}
