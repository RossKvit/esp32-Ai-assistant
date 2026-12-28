// HTTP-клієнт для сервера асистента: надсилає звук шматками (chunked) і читає відповідь потоком.
// Лише сокети POSIX, без Arduino: той самий код збирається на Mac, і його можна перевірити
// зі справжнім сервером без плати (tools/test_talk_client.py).
#pragma once
#include <stddef.h>
#include <stdint.h>

class TalkClient {
 public:
  // cancelled питаємо щонайрідше раз на 50 мс, тож натискання REC перериває будь-яке очікування.
  explicit TalkClient(bool (*cancelled)()) : cancelled_(cancelled) {}
  ~TalkClient() { stop(); }

  bool open(uint32_t addr, uint16_t port, int timeoutMs);   // addr — у мережевому порядку байтів
  void stop();

  // Запит без тіла: GET /health, DELETE /v1/session
  bool request(const char *method, const char *path, const char *token);

  // Голос: beginTalk → sendAudio… → endTalk
  bool beginTalk(const char *token);
  bool sendAudio(const uint8_t *data, size_t len);
  bool endTalk();

  int readStatus(int timeoutMs);                             // код HTTP або 0, якщо відповіді немає
  // >0 — байти звуку, 0 — відповідь повна, -1 — обрив, тайм-аут або скасування
  int readBody(uint8_t *buf, size_t len, int timeoutMs);
  // Код помилки з {"error": "..."}; порожній рядок, якщо його немає
  void readError(char *out, size_t outLen, int timeoutMs);

 private:
  bool waitFor(bool writing, int timeoutMs);
  bool sendAll(const char *data, size_t len);
  int fill(int timeoutMs);                                   // дочитати в in_, якщо він порожній
  bool readLine(char *line, size_t len, int timeoutMs);

  bool (*cancelled_)();
  int fd_ = -1;
  char in_[1460];                                            // один TCP-пакет
  size_t inPos_ = 0, inLen_ = 0;
  bool chunked_ = false, finished_ = false, betweenChunks_ = false;
  long left_ = 0;                                            // скільки байтів лишилося в шматку або тілі; -1 — до закриття
};
