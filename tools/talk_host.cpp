// Запускає src/talk_client.cpp на Mac: шле PCM у темпі мікрофона, як ESP32, і зберігає відповідь.
// Збирає й викликає його tools/test_talk_client.py. Токен — зі змінної оточення DEVICE_TOKEN.
#include <arpa/inet.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <time.h>
#include <unistd.h>
#include "../src/talk_client.h"

static long cancelAt = 0;
static long now() {
  timespec t;
  clock_gettime(CLOCK_MONOTONIC, &t);
  return t.tv_sec * 1000L + t.tv_nsec / 1000000L;
}
static bool cancelled() { return cancelAt && now() >= cancelAt; }

// talk_host <ip> <port> <in.pcm> <out.pcm> <пауза між шматками, мс> <скасувати через мс, 0 = ні>
int main(int argc, char **argv) {
  if (argc != 7) return 2;
  signal(SIGPIPE, SIG_IGN);   // у lwIP на ESP32 такого сигналу немає
  const char *token = getenv("DEVICE_TOKEN") ? getenv("DEVICE_TOKEN") : "test";
  long start = now();
  if (atoi(argv[6])) cancelAt = start + atoi(argv[6]);

  TalkClient http(cancelled);
  if (!http.open(inet_addr(argv[1]), atoi(argv[2]), 1500)) { printf("open failed %ld\n", now() - start); return 1; }
  FILE *in = fopen(argv[3], "rb"), *out = fopen(argv[4], "wb");
  uint8_t buf[1024];
  size_t got;
  bool sent = http.beginTalk(token);
  while (sent && (got = fread(buf, 1, 512, in)) > 0) {
    sent = http.sendAudio(buf, got);
    usleep(atoi(argv[5]) * 1000);
  }
  if (sent) sent = http.endTalk();
  long asked = now();
  int status = http.readStatus(sent ? 35000 : 1000);
  if (status != 200) {
    char code[24] = "";
    if (status) http.readError(code, sizeof(code), 3000);
    printf("status %d %s %ld\n", status, code, now() - start);
    return 1;
  }
  int n;
  long total = 0, first = -1;
  while ((n = http.readBody(buf, sizeof(buf), 3000)) > 0) {
    if (first < 0) first = now() - asked;
    fwrite(buf, 1, n, out);
    total += n;
  }
  fclose(out);
  printf("%s %ld first_ms=%ld\n", n == 0 ? "complete" : "broken", total, first);
  return n == 0 ? 0 : 1;
}
