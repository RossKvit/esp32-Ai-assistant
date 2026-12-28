# ESP32 AI Assistant

A push-to-talk voice assistant built on a classic ESP32. Hold a button, ask a question in Ukrainian, release it, and the answer is spoken back.

<img src="docs/assembled.jpg" alt="Assembled assistant on a breadboard: ESP32, microphone, amplifier with speaker, OLED screen showing READY, two buttons and a volume knob" width="480">

The ESP32 only listens and speaks. Speech understanding, the LLM and speech synthesis run on your own server, a Docker container on a computer in the same WiFi network.

```
ESP32 ──voice (HTTP chunked)──▶ FastAPI server ──audio──▶ Gemini API
      ◀──speech (stream)─────── (Docker)       ◀──text───
                                   └─ Piper: local text-to-speech
```

> **Status:** the server has been tested end to end with the real Gemini API. The assistant runs on the board: it answers spoken questions, and sound, screen and buttons have been checked by hand.

## Features

- Audio is streamed to the server while you speak, so recordings are not limited by the ESP32's RAM (up to 29 s).
- The reply starts playing before it has fully arrived.
- Press REC during a reply to interrupt it and ask something else.
- The assistant remembers recent exchanges, so follow-up questions work.
- The board finds the server by its mDNS name, so a changed IP address does not require reflashing.
- WiFi and server settings are entered over Serial and stored on the board, not in the code.

## Hardware

| Module | Connection to the ESP32 | Power |
|---|---|---|
| ESP32 DevKit (`esp32dev`, no PSRAM needed) | — | USB |
| INMP441 microphone | SCK → 32, WS → 25, SD → 33, L/R → GND | **3.3 V only** |
| MAX98357A amplifier + speaker | BCLK → 27, LRC → 26, DIN → 13 | 5 V |
| SSD1306 OLED 128×64, I2C `0x3C` | SDA → 21, SCK → 22 | 3.3 V |
| REC button | 18 → GND | — |
| PLAY button | 19 → GND | — |
| 10 kΩ potentiometer (volume) | middle leg → 34, outer legs → 3.3 V and GND | 3.3 V |

All modules share a common GND. Full diagram: [docs/schematic.svg](docs/schematic.svg).

**Safety**
- Unplug USB before moving any wires.
- Never power the INMP441 from 5 V.
- Never connect a speaker terminal to GND: the amplifier output is bridged.

## Getting started

You need [Docker Desktop](https://www.docker.com/products/docker-desktop/), [PlatformIO](https://platformio.org/) and a [Gemini API key](https://aistudio.google.com/apikey). The commands below are for macOS. If `pio` is not in your PATH, use `~/.platformio/penv/bin/pio`.

### 1. Start the server

Create the settings file:

```bash
cp -n server/.env.example server/.env
```

Generate a device token. It is a password shared by the board and the server:

```bash
openssl rand -hex 24
```

Open `server/.env`, set `GEMINI_API_KEY` and `DEVICE_TOKEN`, then start the server:

```bash
docker compose -f server/compose.yml up -d --build
```

Check that it responds with `{"status":"ok"}`:

```bash
curl http://localhost:8010/health
```

More details, including asking questions without the board, are in [server/README.md](server/README.md) (in Ukrainian).

### 2. Flash the board

```bash
pio run -t upload
```

### 3. Configure the board

Open the serial monitor (115200 baud):

```bash
pio device monitor
```

Enter the settings one line at a time:

```
ssid <WiFi name>
pass <WiFi password>
host <server computer name>
token <DEVICE_TOKEN from server/.env>
restart
```

- The ESP32 supports **2.4 GHz WiFi only**.
- To get the `host` value on a Mac, run `scutil --get LocalHostName`.
- If your router blocks mDNS, set the address manually with `ip <address>`. The port is 8010 by default; change it with `port <number>`.
- `show` prints the current settings without revealing the password or token.

When the screen shows `Online` and `READY`, the assistant is ready.

## Usage

| Action | Result |
|---|---|
| Hold REC, speak, release | Ask a question |
| Press REC during a reply | Interrupt it and ask again |
| Press PLAY during a reply | Pause or resume |
| Hold PLAY for 1.5 s while idle | Start a new conversation |
| Turn the potentiometer | Change the volume |

Screen states: `READY` → `LISTENING` → `THINKING` → `SPEAKING`.

The server computer must be awake, with Docker running, and on the same network.

## Troubleshooting

| On the screen | What to check |
|---|---|
| `Set up via Serial` | Settings are missing: see step 3 |
| `Connecting to WiFi` | Network name, password, and that the network is 2.4 GHz |
| `Looking for server` | The server is running, the computer is awake and on the same network, `host` is correct |
| `Wrong token` | `token` on the board matches `DEVICE_TOKEN` in `server/.env` |
| `Didn't hear you` | Speak closer to the microphone; check its wiring |
| `Gemini limit, wait` | The API quota is used up: try again later |
| `Gemini error` | Gemini is unavailable or overloaded: see the server logs |

Server logs:

```bash
docker compose -f server/compose.yml logs -f
```

## Development

```bash
pio run                             # build the firmware
pio run -e wokwi                    # build for the Wokwi simulator
python3 tools/test_talk_client.py   # test the firmware HTTP client on a Mac
```

Server tests, run from `server/`:

```bash
docker build --target test -t esp32-assistant-test .
docker run --rm -v "$PWD":/srv esp32-assistant-test
```

The Wokwi simulation (`diagram.json`) covers the screen, buttons and states. Sound and network replies are faked there.

```
src/        firmware: main loop, server connection, HTTP client
include/    sound and network substitutes for the simulator
server/     FastAPI server, Docker files, tests
tools/      tests for the firmware HTTP client
chips/      custom Wokwi modules
docs/       wiring diagram, photo, code of the earlier voice recorder
```

## Privacy and security

- Your voice recordings are sent to the Gemini API. On its free tier, Google uses submitted content to improve its products.
- The server is meant for a trusted home network only: traffic is plain HTTP. Do not forward its port to the internet.
- Every request except `/health` requires the device token.
- `server/.env` holds secrets and is excluded from git. The Gemini key is never stored on the board.
- The board stores the WiFi password and token unencrypted in its flash memory.

## Third-party components

- [Piper](https://github.com/OHF-Voice/piper1-gpl) text-to-speech is licensed under GPL-3.0-or-later. Keep this in mind if you distribute the Docker image.
- The default voice is `uk_UA-tetiana-high` from [piper-voices](https://huggingface.co/rhasspy/piper-voices). Its training dataset is licensed under Apache 2.0.
