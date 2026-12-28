// Зв'язок із сервером. Уся мережа працює в окремій задачі на ядрі 0, поруч із WiFi:
// loop() ніколи не чекає на неї, тож мікрофон, динамік, кнопки й екран не завмирають.
#pragma once
#include <Arduino.h>

enum class Link : uint8_t { NO_CONFIG, NO_WIFI, NO_SERVER, READY };
enum class Talk : uint8_t { IDLE, SENDING, WAITING, RECEIVING, DONE, FAILED };

void netSetup();            // запускає WiFi; викликати до виділення звукового буфера
void netStart();            // виділяє буфер і запускає задачу; викликати останнім у setup()
void netSerial();           // команди налаштування з Serial, викликати в loop()

Link netLink();
Talk netTalk();
const char *netError();     // чому Talk::FAILED, англійською для OLED

bool netBegin();            // почати запит; false — сервер недоступний
bool netPushAudio(const int16_t *samples, size_t n);   // false — буфер повний, мережа не встигає
void netEndAudio();         // запис закінчено, чекаємо відповідь
void netCancel();           // перервати запит і дочекатися, доки задача звільниться
bool netClearHistory();     // нова розмова: сервер забуває попередні репліки

size_t netAudioReady();     // скільки відліків відповіді можна забрати
size_t netPopAudio(int16_t *samples, size_t n);
