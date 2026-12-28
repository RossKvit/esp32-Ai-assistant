#include "talk_client.h"

#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#ifdef ESP_PLATFORM
#include <lwip/sockets.h>
#else
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

static const int SLICE_MS = 50;         // як часто перевіряємо скасування
static const int SEND_TIMEOUT_MS = 5000;

bool TalkClient::waitFor(bool writing, int timeoutMs) {
  for (int waited = 0; waited < timeoutMs; waited += SLICE_MS) {
    if (cancelled_()) return false;
    fd_set set;
    FD_ZERO(&set);
    FD_SET(fd_, &set);
    timeval tv = {0, SLICE_MS * 1000};
    int ready = select(fd_ + 1, writing ? nullptr : &set, writing ? &set : nullptr, nullptr, &tv);
    if (ready > 0) return true;
    if (ready < 0 && errno != EINTR) return false;
  }
  return false;
}

bool TalkClient::open(uint32_t addr, uint16_t port, int timeoutMs) {
  stop();
  fd_ = socket(AF_INET, SOCK_STREAM, 0);
  if (fd_ < 0) return false;
  fcntl(fd_, F_SETFL, fcntl(fd_, F_GETFL, 0) | O_NONBLOCK);
  int on = 1;
  setsockopt(fd_, IPPROTO_TCP, TCP_NODELAY, &on, sizeof(on));   // не притримувати дрібні шматки звуку

  sockaddr_in to = {};
  to.sin_family = AF_INET;
  to.sin_port = htons(port);
  to.sin_addr.s_addr = addr;
  if (connect(fd_, (sockaddr *)&to, sizeof(to)) != 0) {
    int error = errno;
    socklen_t len = sizeof(error);
    if (error != EINPROGRESS || !waitFor(true, timeoutMs) ||
        getsockopt(fd_, SOL_SOCKET, SO_ERROR, &error, &len) != 0 || error != 0) {
      stop();
      return false;
    }
  }
  return true;
}

void TalkClient::stop() {
  if (fd_ >= 0) close(fd_);
  fd_ = -1;
  inPos_ = inLen_ = 0;
  chunked_ = finished_ = betweenChunks_ = false;
  left_ = 0;
}

bool TalkClient::sendAll(const char *data, size_t len) {
  while (len > 0) {
    if (fd_ < 0 || cancelled_()) return false;
    int n = send(fd_, data, len, 0);
    if (n > 0) {
      data += n;
      len -= n;
    } else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
      if (!waitFor(true, SEND_TIMEOUT_MS)) return false;
    } else {
      return false;
    }
  }
  return true;
}

bool TalkClient::request(const char *method, const char *path, const char *token) {
  char head[320];
  int n = snprintf(head, sizeof(head),
                   "%s %s HTTP/1.1\r\nHost: assistant\r\nAuthorization: Bearer %s\r\n"
                   "X-Device-Id: esp32\r\nConnection: close\r\n\r\n",
                   method, path, token);
  return n < (int)sizeof(head) && sendAll(head, n);
}

bool TalkClient::beginTalk(const char *token) {
  char head[384];
  int n = snprintf(head, sizeof(head),
                   "POST /v1/talk HTTP/1.1\r\nHost: assistant\r\nAuthorization: Bearer %s\r\n"
                   "X-Device-Id: esp32\r\nContent-Type: audio/l16; rate=16000; channels=1\r\n"
                   "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n",
                   token);
  return n < (int)sizeof(head) && sendAll(head, n);
}

bool TalkClient::sendAudio(const uint8_t *data, size_t len) {
  if (len == 0) return true;   // порожній шматок означав би кінець запису
  char size[12];
  int n = snprintf(size, sizeof(size), "%x\r\n", (unsigned)len);
  return sendAll(size, n) && sendAll((const char *)data, len) && sendAll("\r\n", 2);
}

bool TalkClient::endTalk() { return sendAll("0\r\n\r\n", 5); }

int TalkClient::fill(int timeoutMs) {
  if (inPos_ < inLen_) return 1;
  while (fd_ >= 0) {
    int n = recv(fd_, in_, sizeof(in_), 0);
    if (n > 0) {
      inPos_ = 0;
      inLen_ = n;
      return 1;
    }
    if (n == 0) return 0;   // сервер закрив з'єднання
    if (errno != EAGAIN && errno != EWOULDBLOCK) return -1;
    if (!waitFor(false, timeoutMs)) return -1;
  }
  return -1;
}

bool TalkClient::readLine(char *line, size_t len, int timeoutMs) {
  size_t used = 0;
  while (fill(timeoutMs) > 0) {
    char c = in_[inPos_++];
    if (c == '\n') {
      if (used > 0 && line[used - 1] == '\r') used--;
      line[used] = 0;
      return true;
    }
    if (used < len - 1) line[used++] = c;   // задовгий заголовок обрізаємо, він нам не потрібен
  }
  return false;
}

int TalkClient::readStatus(int timeoutMs) {
  char line[128];
  if (!readLine(line, sizeof(line), timeoutMs) || strncmp(line, "HTTP/1.", 7) != 0) return 0;
  const char *space = strchr(line, ' ');
  int status = space ? atoi(space) : 0;

  chunked_ = false;
  left_ = -1;
  while (readLine(line, sizeof(line), timeoutMs)) {
    if (line[0] == 0) {
      if (chunked_) left_ = 0;
      finished_ = !chunked_ && left_ == 0;
      return status;
    }
    if (strncasecmp(line, "Content-Length:", 15) == 0) left_ = atol(line + 15);
    if (strncasecmp(line, "Transfer-Encoding:", 18) == 0 && strstr(line, "chunked")) chunked_ = true;
  }
  return 0;
}

int TalkClient::readBody(uint8_t *buf, size_t len, int timeoutMs) {
  if (finished_) return 0;
  if (chunked_ && left_ == 0) {
    char line[32];
    if (betweenChunks_ && !readLine(line, sizeof(line), timeoutMs)) return -1;   // \r\n після шматка
    if (!readLine(line, sizeof(line), timeoutMs)) return -1;
    char *end;
    left_ = strtol(line, &end, 16);
    if (end == line || left_ < 0) return -1;
    betweenChunks_ = true;
    if (left_ == 0) {   // лише нульовий шматок означає, що відповідь дійшла повністю
      finished_ = true;
      return 0;
    }
  }
  int got = fill(timeoutMs);
  if (got == 0 && !chunked_ && left_ < 0) {
    finished_ = true;
    return 0;
  }
  if (got <= 0) return -1;
  size_t n = inLen_ - inPos_;
  if (n > len) n = len;
  if (left_ >= 0 && n > (size_t)left_) n = left_;
  memcpy(buf, in_ + inPos_, n);
  inPos_ += n;
  if (left_ > 0) left_ -= n;
  if (!chunked_ && left_ == 0) finished_ = true;
  return n;
}

void TalkClient::readError(char *out, size_t outLen, int timeoutMs) {
  char body[256];
  size_t used = 0;
  int n;
  while (used < sizeof(body) - 1 &&
         (n = readBody((uint8_t *)body + used, sizeof(body) - 1 - used, timeoutMs)) > 0) used += n;
  body[used] = 0;

  out[0] = 0;
  const char *p = strstr(body, "\"error\"");
  if (p) p = strchr(p + 7, '"');   // повний розбір JSON заради одного поля не потрібен
  if (!p) return;
  const char *end = strchr(++p, '"');
  if (!end) return;
  size_t len = end - p;
  if (len > outLen - 1) len = outLen - 1;
  memcpy(out, p, len);
  out[len] = 0;
}
