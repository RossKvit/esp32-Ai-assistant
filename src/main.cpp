// =====================================================================
//  ESP32 AI-АСИСТЕНТ — «вуха і рот» для сервера на Mac
//
//  INMP441 (мікрофон, I2S0):   VDD→3V3  GND→GND  L/R→GND
//                              SCK→32   WS→25    SD→33
//  MAX98357A (динамік, I2S1):  Vin→5V   GND→GND
//                              BCLK→27  LRC→26   DIN→13
//  OLED SSD1306 (I2C):         VDD→3V3  GND→GND  SCK→22  SDA→21
//  REC  — тактова кнопка:      18 → GND
//  PLAY — тактова кнопка:      19 → GND
//  Гучність — потенціометр:    крайні ніжки → 3V3 і GND, середня → 34
//
//  Тримай REC і говори, відпусти — асистент відповість.
//  REC під час відповіді перебиває її. PLAY: пауза → продовжити.
//  PLAY довго (1.5 с) у спокої — нова розмова.
//  WiFi, адреса й токен задаються командами в Serial (115200), див. server_link.cpp.
// =====================================================================
#include <Arduino.h>
#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#ifndef WOKWI_SIM
#include <driver/i2s_std.h>
#endif
#include "server_link.h"

// ================== Піни ==================
const int MIC_SCK = 32, MIC_WS = 25, MIC_SD = 33;      // INMP441
const int SPK_BCLK = 27, SPK_LRC = 26, SPK_DIN = 13;   // MAX98357A
const int BTN_REC  = 18;   // кнопка на GND
const int BTN_PLAY = 19;   // кнопка на GND
const int POT_PIN  = 34;   // АЦП1 — працює і з увімкненим WiFi (АЦП2 — ні)

// ================== Дисплей ==================
#define SCREEN_W 128
#define SCREEN_H 64
Adafruit_SSD1306 display(SCREEN_W, SCREEN_H, &Wire, -1);

// ================== Аудіо ==================
const int SAMPLE_RATE = 16000;   // 16 кГц — стандарт для мови
const int GAIN_SHIFT  = 14;      // підсилення запису: МЕНШЕ число = ГУЧНІШЕ (пробуй 12..16)
const int CHUNK       = 256;     // відліків за одне читання/запис (16 мс)
const int DMA_BUFFERS = 8;
const int DMA_SAMPLES = DMA_BUFFERS * CHUNK;   // скільки звуку «в черзі» у DMA (~128 мс)

const size_t MIN_SAMPLES = SAMPLE_RATE * 3 / 10;   // коротше сервер не приймає (0.3 с)
const size_t MAX_SAMPLES = SAMPLE_RATE * 29;       // сервер приймає до 30 с (MAX_RECORD_SECONDS)
const size_t PREBUFFER   = SAMPLE_RATE * 3 / 10;   // запас перед стартом відповіді, щоб WiFi не рвав звук

// ================== Стан ==================
enum State { IDLE, LISTENING, THINKING, SPEAKING, PAUSED };
State state = IDLE;

size_t recorded = 0;            // відліків у поточному записі
int level = 0;                  // гучність останнього шматка (для індикатора)
const char *notice = nullptr;   // повідомлення в IDLE: помилка або підтвердження
bool noticeIsError = false;

float potFiltered = 0;      // згладжене значення потенціометра (0..4095)
int volumePercent = 0;      // те, що показуємо на екрані
int volumeQ8 = 0;           // множник гучності у форматі x/256 (для швидкої цілочисельної математики)
unsigned long lastDraw = 0;

// ================== Кнопки ==================
// Стан змінюється, лише коли контакт стабільний 25 мс: дребезг при відпусканні REC
// інакше виглядав би як нове натискання й скасовував би щойно надісланий запит.
struct Button {
  int pin;
  bool down = false;
  bool changed = false;            // стан змінився під час останнього update()
  unsigned long downAt = 0;
  unsigned long stableAt = 0;

  explicit Button(int p) : pin(p) {}
  void update() {
    bool raw = digitalRead(pin) == LOW;   // кнопка замикає пін на GND
    unsigned long now = millis();
    changed = false;
    if (raw == down) {
      stableAt = now;
    } else if (now - stableAt >= 25) {
      down = raw;
      changed = true;
      stableAt = now;
      if (down) downAt = now;
    }
  }
  bool pressed() const { return changed && down; }
};
Button btnRec(BTN_REC), btnPlay(BTN_PLAY);
bool longPressDone = false;

// ================== I2S ==================
#ifdef WOKWI_SIM
#include "sim_audio.h"   // у симуляторі немає мікрофона й динаміка
#else
i2s_chan_handle_t micChan = nullptr;   // I2S0, вхід
i2s_chan_handle_t spkChan = nullptr;   // I2S1, вихід

// ESP_ERROR_CHECK: якщо I2S не стартує, у Serial буде причина, а не мовчазна тиша
void setupMic() {
  i2s_chan_config_t chan = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);   // ESP32 дає такт, мікрофон шле дані
  chan.dma_desc_num = DMA_BUFFERS;                          // кільце з 8 DMA-буферів
  chan.dma_frame_num = CHUNK;
  ESP_ERROR_CHECK(i2s_new_channel(&chan, nullptr, &micChan));

  i2s_std_config_t cfg = {};
  cfg.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SAMPLE_RATE);
  // INMP441: 24 біти в 32-бітному кадрі
  cfg.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT, I2S_SLOT_MODE_MONO);
  cfg.slot_cfg.slot_mask = I2S_STD_SLOT_LEFT;               // L/R на GND = лівий (якщо тиша — спробуй I2S_STD_SLOT_RIGHT)
  cfg.gpio_cfg.mclk = I2S_GPIO_UNUSED;
  cfg.gpio_cfg.bclk = (gpio_num_t)MIC_SCK;
  cfg.gpio_cfg.ws = (gpio_num_t)MIC_WS;
  cfg.gpio_cfg.dout = I2S_GPIO_UNUSED;
  cfg.gpio_cfg.din = (gpio_num_t)MIC_SD;
  ESP_ERROR_CHECK(i2s_channel_init_std_mode(micChan, &cfg));
  ESP_ERROR_CHECK(i2s_channel_enable(micChan));
}

void setupSpeaker() {
  i2s_chan_config_t chan = I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
  chan.dma_desc_num = DMA_BUFFERS;
  chan.dma_frame_num = CHUNK;
  chan.auto_clear = true;          // скінчилися дані — DMA сам шле тишу
  ESP_ERROR_CHECK(i2s_new_channel(&chan, &spkChan, nullptr));

  i2s_std_config_t cfg = {};
  cfg.clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(SAMPLE_RATE);
  // стерео-кадри, в обидва канали той самий звук
  cfg.slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT, I2S_SLOT_MODE_STEREO);
  cfg.gpio_cfg.mclk = I2S_GPIO_UNUSED;
  cfg.gpio_cfg.bclk = (gpio_num_t)SPK_BCLK;
  cfg.gpio_cfg.ws = (gpio_num_t)SPK_LRC;
  cfg.gpio_cfg.dout = (gpio_num_t)SPK_DIN;
  cfg.gpio_cfg.din = I2S_GPIO_UNUSED;
  ESP_ERROR_CHECK(i2s_channel_init_std_mode(spkChan, &cfg));
  ESP_ERROR_CHECK(i2s_channel_enable(spkChan));
}

// Миттєва тиша. Готової функції в новому драйвері немає, тож зупиняємо канал
// і заповнюємо всю чергу DMA нулями — інакше після старту дограв би старий звук.
void silenceSpeaker() {
  static const int16_t zeros[CHUNK * 2] = {};
  size_t loaded;
  i2s_channel_disable(spkChan);
  do {
    loaded = 0;
    if (i2s_channel_preload_data(spkChan, zeros, sizeof(zeros), &loaded) != ESP_OK) break;
  } while (loaded == sizeof(zeros));   // завантажилось менше — черга повна
  i2s_channel_enable(spkChan);
}

// Чекає, доки DMA заповнить наступний буфер
void micRead(int32_t *buf, size_t bytes, size_t *bytesRead) {
  i2s_channel_read(micChan, buf, bytes, bytesRead, portMAX_DELAY);
}

// Чекає, доки в черзі DMA звільниться місце
void speakerWrite(const int16_t *buf, size_t bytes) {
  size_t written;
  i2s_channel_write(spkChan, buf, bytes, &written, portMAX_DELAY);
}
#endif

// ================== Гучність ==================
// Повертає true, якщо відсоток на екрані змінився
bool readVolume() {
  int raw = analogRead(POT_PIN);                       // 0..4095
  potFiltered = potFiltered * 0.85f + raw * 0.15f;     // АЦП ESP32 шумний — згладжуємо

  float x = potFiltered / 4095.0f;
  if (x < 0.02f) x = 0;                                // мертва зона внизу = повна тиша
  // Квадрат: вухо сприймає гучність логарифмічно, тож лінійна ручка
  // «вся гучність у першій чверті». x² дає рівномірніше відчуття.
  float vol = x * x;
  volumeQ8 = (int)(vol * 256.0f);

  int percent = (int)(x * 100.0f + 0.5f);
  if (percent != volumePercent) {
    volumePercent = percent;
    return true;
  }
  return false;
}

// ================== Екран ==================
void drawStateIcon() {
  switch (state) {
    case IDLE:      // «стоп» — квадрат
      display.fillRect(2, 2, 11, 11, SSD1306_WHITE);
      break;
    case LISTENING: // блимаюча точка запису
      if ((millis() / 400) % 2 == 0) display.fillCircle(8, 7, 6, SSD1306_WHITE);
      else                           display.drawCircle(8, 7, 6, SSD1306_WHITE);
      break;
    case THINKING:  // три крапки по черзі
      for (int i = 0; i < 3; i++) {
        if ((int)(millis() / 300) % 3 == i) display.fillCircle(3 + i * 5, 8, 2, SSD1306_WHITE);
        else                                display.drawPixel(3 + i * 5, 8, SSD1306_WHITE);
      }
      break;
    case SPEAKING:  // трикутник «відтворення»
      display.fillTriangle(3, 1, 3, 14, 14, 7, SSD1306_WHITE);
      break;
    case PAUSED:    // дві смужки «пауза»
      display.fillRect(3, 1, 4, 14, SSD1306_WHITE);
      display.fillRect(10, 1, 4, 14, SSD1306_WHITE);
      break;
  }
}

void drawVolume() {
  // Значок динаміка + відсоток у правому куті жовтої зони
  display.fillRect(88, 5, 3, 6, SSD1306_WHITE);
  display.fillTriangle(90, 8, 95, 3, 95, 13, SSD1306_WHITE);
  display.setTextSize(1);
  display.setCursor(99, 4);
  display.print(volumePercent);
  display.print("%");
}

const char *linkText() {
  switch (netLink()) {
    case Link::NO_CONFIG: return "No setup";
    case Link::NO_WIFI:   return "WiFi...";
    case Link::NO_SERVER: return "Server...";
    default:              return "Online";
  }
}

const char *hintText() {
  if (state == IDLE && notice) return notice;
  switch (state) {
    case LISTENING: return "Release to send";
    case THINKING:  return "REC: cancel";
    case SPEAKING:  return "PLAY:pause REC:ask";
    case PAUSED:    return "PLAY:resume REC:ask";
    default:        break;
  }
  switch (netLink()) {
    case Link::NO_CONFIG: return "Set up via Serial";
    case Link::NO_WIFI:   return "Connecting to WiFi";
    case Link::NO_SERVER: return "Looking for server";
    default:              return "Hold REC and speak";
  }
}

void drawUI() {
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);

  // ---- Жовта зона (верхні 16 px): стан + зв'язок + гучність ----
  drawStateIcon();
  display.setTextSize(1);
  display.setCursor(22, 4);
  display.print(linkText());
  drawVolume();

  // ---- Блакитна зона: стан великими літерами ----
  display.setTextSize(2);
  display.setCursor(0, 20);
  switch (state) {
    case IDLE:      display.print(notice && noticeIsError ? "ERROR" : netLink() == Link::READY ? "READY" : "WAIT"); break;
    case LISTENING: display.print("LISTENING"); break;
    case THINKING:  display.print("THINKING");  break;
    case SPEAKING:  display.print("SPEAKING");  break;
    case PAUSED:    display.print("PAUSED");    break;
  }

  // ---- Смужка: рівень голосу або відповіді ----
  if (state == LISTENING || state == SPEAKING) {
    // корінь робить тихі звуки помітнішими
    int w = (int)(sqrtf(level / 32767.0f) * SCREEN_W);
    display.fillRect(0, 42, w, 6, SSD1306_WHITE);
  }

  // ---- Підказка внизу ----
  display.setTextSize(1);
  display.setCursor(0, 56);
  display.print(hintText());
  if (state == LISTENING) {
    display.setCursor(104, 56);
    display.print(recorded / SAMPLE_RATE);
    display.print("s");
  }

  display.display();
  lastDraw = millis();
}

void setState(State next) {
  state = next;
  level = 0;
  drawUI();
}

void toIdle(const char *text = nullptr, bool isError = false) {
  notice = text;
  noticeIsError = isError;
  if (text) Serial.printf("%s %s\n", isError ? "✗" : "✓", text);
  setState(IDLE);
}

// ================== Запис ==================
// Блокує loop(), доки тримаєш REC. Звук одразу йде в мережеву задачу, у RAM він не накопичується.
void recordWhileHeld() {
  silenceSpeaker();   // якщо асистент говорив — одразу тиша
  netCancel();
  if (!netBegin()) {
    toIdle();         // причину (WiFi, сервер, налаштування) показує сам екран
    return;
  }

  int32_t raw[CHUNK];
  int16_t samples[CHUNK];
  size_t bytesRead;

  // Поки ми не слухали, DMA накопичив ~128 мс старого звуку — викидаємо
  for (int i = 0; i < DMA_BUFFERS; i++) micRead(raw, sizeof(raw), &bytesRead);

  recorded = 0;
  notice = nullptr;
  float prevX = 0, prevY = 0;   // стан фільтра постійної складової
  int peak = 0;
  setState(LISTENING);
  Serial.println("● LISTENING");

  bool tooSlow = false;
  while (btnRec.down && recorded < MAX_SAMPLES && netTalk() != Talk::FAILED) {
    // Чекає, доки DMA заповнить наступний буфер. Навіть якщо екран оновлюється 25 мс,
    // звук не губиться: DMA тим часом складає його в інші буфери кільця.
    micRead(raw, sizeof(raw), &bytesRead);

    size_t n = bytesRead / sizeof(int32_t);
    int chunkPeak = 0;
    for (size_t i = 0; i < n; i++) {
      float x = (float)(raw[i] >> GAIN_SHIFT);     // 32 → 16 біт + гучність
      float y = x - prevX + 0.995f * prevY;        // прибираємо постійну складову
      prevX = x;
      prevY = y;
      if (y > 32767.0f) y = 32767.0f;
      if (y < -32768.0f) y = -32768.0f;
      samples[i] = (int16_t)y;
      if (abs(samples[i]) > chunkPeak) chunkPeak = abs(samples[i]);
    }
    level = chunkPeak;
    if (chunkPeak > peak) peak = chunkPeak;

    // Запис із пропуском модель зрозуміла б неправильно, тож краще чесна помилка
    if (!netPushAudio(samples, n)) {
      tooSlow = true;
      break;
    }
    recorded += n;

    btnRec.update();
    if (millis() - lastDraw > 150) drawUI();
  }

  Serial.printf("■ %.1f с, пік %d із 32767\n", recorded / (float)SAMPLE_RATE, peak);
  if (peak < 1000)  Serial.println("  тихо — зменш GAIN_SHIFT на 1-2");
  if (peak > 30000) Serial.println("  на межі — збільш GAIN_SHIFT на 1");

  if (tooSlow) {
    netCancel();
    toIdle("WiFi too slow", true);
  } else if (netTalk() != Talk::FAILED && recorded < MIN_SAMPLES) {
    netCancel();
    toIdle("Hold REC longer");
  } else {
    netEndAudio();
    setState(THINKING);   // помилку, якщо вона вже сталася, покаже followTalk()
  }
}

// ================== Відповідь ==================
// Відправляє в динамік ОДИН шматок (16 мс) і повертається — тож loop() встигає
// реагувати на кнопки, потенціометр і оновлювати екран прямо під час відтворення.
void playStep() {
  int16_t mono[CHUNK];
  int16_t frame[CHUNK * 2];   // стерео-пари (лівий, правий)
  size_t n = netPopAudio(mono, CHUNK);

  int peak = 0;
  for (size_t i = 0; i < n; i++) {
    if (abs(mono[i]) > peak) peak = abs(mono[i]);
    int16_t s = (int16_t)(((int32_t)mono[i] * volumeQ8) >> 8);   // застосовуємо гучність
    frame[2 * i]     = s;
    frame[2 * i + 1] = s;
  }
  level = peak;
  speakerWrite(frame, n * 2 * sizeof(int16_t));
}

// Стежить за запитом і переводить THINKING → SPEAKING → IDLE
void followTalk() {
  // Спершу стан, потім буфер: DONE ставиться після останнього байта,
  // тож у зворотному порядку можна було б обрізати кінець відповіді
  Talk talk = netTalk();
  size_t ready = netAudioReady();
  bool finished = talk == Talk::DONE || talk == Talk::FAILED;

  if (state == THINKING && (ready >= PREBUFFER || (finished && ready > 0))) {
    setState(SPEAKING);
    Serial.println("▶ SPEAKING");
  }
  if (state == SPEAKING && ready > 0) {
    playStep();
  } else if (finished) {
    // Почуте до обриву дограли, тепер можна сказати про помилку.
    // DMA сам дограє те, що в черзі, і перейде на тишу (auto_clear)
    if (talk == Talk::FAILED) toIdle(netError(), true);
    else if (state == THINKING) toIdle("New chat started");   // DONE без звуку дає лише очищення історії
    else toIdle();
  } else {
    delay(2);   // мережа відстала: динамік тим часом грає тишу
  }
}

void handlePlayButton() {
  if (btnPlay.pressed()) {
    longPressDone = false;
    if (state == SPEAKING) {
      setState(PAUSED);     // ~128 мс із черги DMA ще дограють, зате жоден склад не загубиться
    } else if (state == PAUSED) {
      setState(SPEAKING);
    }
  }
  if (state == IDLE && btnPlay.down && !longPressDone && millis() - btnPlay.downAt > 1500) {
    longPressDone = true;
    if (netClearHistory()) setState(THINKING);
  }
}

// ================== Arduino ==================
void setup() {
  Serial.setRxBufferSize(512);        // щоб вставлений токен не губився, доки loop() малює екран
  Serial.begin(115200);
  delay(300);

  pinMode(BTN_REC, INPUT_PULLUP);
  pinMode(BTN_PLAY, INPUT_PULLUP);
  analogReadResolution(12);           // 0..4095

  Wire.begin(21, 22);
  if (!display.begin(SSD1306_SWITCHCAPVCC, 0x3C)) {
    Serial.println("OLED не знайдено!");
    while (true) delay(1000);
  }

  setupMic();
  setupSpeaker();
  netSetup();

  potFiltered = analogRead(POT_PIN);   // стартуємо фільтр з реального положення ручки
  readVolume();

  // Буфер звуку виділяємо ОСТАННІМ: дисплей, DMA-буфери I2S і WiFi теж беруть пам'ять
  netStart();
  Serial.println("Асистент готовий");
  drawUI();
}

void loop() {
  netSerial();
  btnRec.update();
  btnPlay.update();

  // REC має пріоритет: натиснув — нове запитання, навіть якщо асистент говорить.
  // Саме натискання, а не утримання: після ліміту 29 с запис не має початися знову сам.
  if (btnRec.pressed()) {
    recordWhileHeld();
    return;
  }

  bool volumeChanged = readVolume();
  handlePlayButton();

  if (state == THINKING || state == SPEAKING) followTalk();
  else delay(5);

  // Оновлюємо екран: анімація, рівень, зв'язок, ручка гучності
  if (volumeChanged || millis() - lastDraw > 150) drawUI();
}
