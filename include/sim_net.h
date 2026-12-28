// Заміна мережі для симулятора Wokwi (збірка `pio run -e wokwi`): сервер на Mac звідти недоступний.
// Відповідь вдавана: півтори секунди «думає», потім 3 с тиші. Кожен третій запит — помилка,
// щоб було видно й цей екран. Підключається лише з server_link.cpp.
#pragma once

static void simWait(unsigned long ms) {
  for (unsigned long start = millis(); millis() - start < ms && !cancelled();) delay(10);
}

static void netTask(void *) {
  static uint8_t buf[1024];
  int requests = 0;
  delay(1500);
  link_ = Link::READY;
  for (;;) {
    Job now = job;
    if (now == Job::NONE) {
      delay(10);
      continue;
    }
    if (now == Job::TALK) {
      size_t total = 0;
      while (!cancelled()) {
        bool last = recordingDone;
        size_t n = xStreamBufferReceive(audioBuf, buf, sizeof(buf), pdMS_TO_TICKS(20));
        total += n;
        if (!n && last) break;
      }
      Serial.printf("[SIM] надіслано %.1f с\n", total / 32000.0f);
      simWait(1500);
      if (!cancelled() && ++requests % 3 == 0) {
        fail("Gemini error");
      } else if (!cancelled()) {
        talk_ = Talk::RECEIVING;
        memset(buf, 0, sizeof(buf));
        for (int i = 0; i < 94 && storeReply(buf, sizeof(buf)); i++) {}   // 94 КБ ≈ 3 с
        if (!cancelled()) talk_ = Talk::DONE;
      }
    } else {
      simWait(300);
      talk_ = Talk::DONE;
    }
    job = Job::NONE;
  }
}

void netSetup() { link_ = Link::NO_SERVER; }
void netSerial() {}
