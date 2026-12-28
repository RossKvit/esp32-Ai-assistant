// Заміна мікрофона й динаміка для симулятора Wokwi (збірка `pio run -e wokwi`).
// Wokwi не має INMP441 і MAX98357A, а I2S підтримує лише частково, тож i2s-виклики
// могли б чекати вічно. Тут мікрофон «чує» тон, а динамік лише витримує реальний час.
// На справжній платі цей файл не використовується.
#pragma once
#include <Arduino.h>

const unsigned long SIM_QUEUE_MS = 1000UL * DMA_SAMPLES / SAMPLE_RATE;   // ~128 мс, як справжня черга DMA

unsigned long simMicDue = 0;   // коли буде готовий наступний шматок запису
unsigned long simSpkEnd = 0;   // коли дограє все, що в черзі динаміка
uint32_t simPhase = 0;

void setupMic()       { Serial.println("[SIM] мікрофон: тестовий тон 400 Гц"); }
void setupSpeaker()   { Serial.println("[SIM] динамік: без звуку, лише таймінг"); }
void silenceSpeaker() { simSpkEnd = millis(); }

void micRead(int32_t *buf, size_t bytes, size_t *bytesRead) {
  size_t n = bytes / sizeof(int32_t);
  for (size_t i = 0; i < n; i++, simPhase++) {
    int tri = abs((int)(simPhase % 40) - 20) - 10;                                // −10..10, період 40 відліків = 400 Гц
    int env = abs((int)(simPhase % SAMPLE_RATE) - SAMPLE_RATE / 2) / 10;          // 0..800: гучність «дихає» раз на секунду
    buf[i] = (int32_t)(tri * env + 500) * (1 << GAIN_SHIFT);                      // +500 — постійна складова, її має прибрати фільтр
  }
  *bytesRead = bytes;

  // Як у DMA: якщо забарилися, віддаємо накопичене одразу, але не більше, ніж влазить у чергу
  unsigned long now = millis();
  if ((long)(now - simMicDue) > (long)SIM_QUEUE_MS) simMicDue = now - SIM_QUEUE_MS;
  simMicDue += 1000UL * n / SAMPLE_RATE;
  if ((long)(simMicDue - now) > 0) delay(simMicDue - now);
}

void speakerWrite(const int16_t *, size_t bytes) {
  unsigned long now = millis();
  if ((long)(now - simSpkEnd) > 0) simSpkEnd = now;               // черга спорожніла
  simSpkEnd += 1000UL * (bytes / 4) / SAMPLE_RATE;                // 4 байти на стерео-кадр
  long wait = (long)(simSpkEnd - now) - (long)SIM_QUEUE_MS;
  if (wait > 0) delay(wait);                                      // черга повна — чекаємо, як i2s_channel_write
}
