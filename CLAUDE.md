# Robocall Project

Automated phone calling system using a real Android phone (OnePlus 6T) connected via wireless ADB and Bluetooth (HFP audio), with real-time AI voice agent via OpenAI Realtime API.

## Setup

### Prerequisites
- OnePlus 6T connected via wireless ADB (IP: 192.168.0.29, port varies)
- Wireless debugging enabled in Developer Options (Android 11+)
- Already paired — just need `adb connect 192.168.0.29:<port>` after reboot
- Bluetooth paired between phone (64:A2:F9:B8:21:94) and PC (buzastation)
- BlueZ configured with `--noplugin=hfp-hf,hfp-ag`
- WirePlumber configured with logind/seat-monitoring disabled
- Other users' WirePlumber instances killed
- Dual SIM: SIM 1 is stc ksa (+966505501494, outgoing calls only, no incoming), SIM 2 is disabled/OUT_OF_SERVICE
- No SIM picker needed — calls go through SIM 1 automatically

### Start
```bash
./start_bluetooth.sh
```

### Make a call (full pipeline)
```bash
./make_call.sh [number] [wav_file]
```

### Make a call (manual)
```bash
# Dial
adb shell "am start -a android.intent.action.CALL -d tel:+966XXXXXXXXX"

# Wait for call to connect, then SCO nodes appear:
# Play audio to caller:
pw-play --target=bluez_output.64_A2_F9_B8_21_94.1 file_mono16k.wav

# Record from caller:
pw-record --target=bluez_input.64_A2_F9_B8_21_94.0 --rate=16000 --channels=1 recording.wav

# Hang up:
adb shell "input keyevent KEYCODE_ENDCALL"
```

## Audio routing

- SCO nodes appear as PipeWire **Streams** during active calls (not Sinks/Sources)
- Use `pw-dump` to find them (not `pactl list`)
- SCO sink (PC→phone): `bluez_output.64_A2_F9_B8_21_94.1` (factory: api.bluez5.sco.sink)
- SCO source (phone→PC): `bluez_input.64_A2_F9_B8_21_94.0` (factory: api.bluez5.sco.source)
- Codec: mSBC at 16kHz
- Audio files MUST be mono for pw-play to work with SCO sink
- Convert: `ffmpeg -y -i input.wav -ac 1 -ar 16000 output.wav`

## Architecture
- **Dialing**: ADB intents
- **Audio**: Bluetooth HFP via PipeWire SCO nodes (native backend, mSBC codec)
- **AI Voice**: OpenAI Realtime API (WebSocket, PCM16 24kHz, Arabic)

## Important notes
- SIM 1 (stc ksa, +966505501494) can only make outgoing calls, not receive them
- Cellular signal can be flaky — scripts must retry with 30s waits
- NEVER toggle airplane mode — kills wireless ADB connection
- Call state tracked via `dumpsys telecom` TC@ID entries
- All call transcripts are logged to `logs/` (realtime_*.log, claude_*.log)

### AI voice call
```bash
# Outgoing AI call
uv run python ai_call.py +966XXXXXXXXX

# Listen for incoming calls (auto-answer with AI)
uv run python ai_call.py --listen

# Custom instructions, voice, max duration
uv run python ai_call.py +966XXXXXXXXX -i "أنت وكيل خدمة عملاء" --voice coral --max-duration 120
```

### OpenAI down
When OpenAI cannot be reached within 6 s, refuses the key or quota, or drops mid-call, the other person hears
`openai_down_ar.pcm` (`_en` when they spoke only English), the call ends, and the owner gets a WhatsApp message with the
number to call back (`WAHA_BASE_URL`, `WAHA_API_KEY`, `WAHA_CHAT_ID` from the environment or `~/.env`). Code:
`openai_down.py`, the same file as in agent-chatbot-poc `voice-agent/phone/`.

### HTTP API for other services (`api.py`, port 8120)
Bearer `ROBOCALL_API_TOKEN`. `POST /sms` `{to, text}` and `GET /sms/{id}` send from the phone's SIM over adb with no app
installed (`sms.py`), `POST /calls` goes to the voice agent on the same machine (humain-phone, the one dialler),
`GET /health`. Contract and status codes: `api.py`'s docstring. Runs as `robocall-api.service` from its own folder
`~/robocall-api`, so updating `~/robocall` never touches it. Never restart the adb server: the call listener shares it.
- `ROBOCALL_SMS_SUB` = Android's subscription id of the SIM (`adb shell dumpsys isub`); it changes when a SIM is swapped.
- 40 SMS a day and 20 s between two (`ROBOCALL_SMS_PER_DAY`, `ROBOCALL_SMS_GAP_S`): an operator may block a SIM that
  sends many similar texts.
- `ROBOCALL_SMS_OWN` = the sending SIM's own number: the SIM texts itself before it is trusted (a pass holds 1 h, a failure
  2 h) and `/sms` answers 503 while its texts do not arrive, so the caller's next provider sends. On 2026-12-27 the
  operator accepted every code and delivered none. A pass proves delivery to itself only, not to other networks.
- `sms.SEND` is the SMS service's transaction number on this phone's Android 11; check it again after an Android update.

### DTMF (IVR navigation)
```python
from robocall import Call
Call.send_dtmf("1234#")  # Send keypad digits during active call
```

### Claude voice call (Whisper STT + Claude CLI + OpenAI TTS)
```bash
# Outgoing
uv run python claude_call.py +966XXXXXXXXX

# Listen for incoming
uv run python claude_call.py --listen

# Custom instructions
uv run python claude_call.py +966XXXXXXXXX -i "Book a dentist appointment for Faris"
```

### MCP Server
```bash
uv run python mcp_server.py
```
Tools: check_status, make_call, hangup, send_dtmf, play_audio, record_call,
  start_ai_call, start_listener, start_claude_call, start_claude_listener, stop_listener

## Two voice modes
- **OpenAI Realtime** (`ai_call.py`): Low latency (~700ms), uses GPT-4o-realtime, $0.50/call
- **Claude** (`claude_call.py`): Higher latency (~2-4s), uses Claude CLI + Whisper + TTS, cheaper

## Project setup
- Python 3.12, managed with `uv`
- Linting: `ruff`
- Tests: `uv run pytest tests/ -v`
- Dependencies: `websockets`, `mcp`, `openai`, `anthropic`, `pysilero-vad`

## Key Files
- `robocall.py` - Core SDK: Robocall + Call classes (dialing, SCO, DTMF, recording)
- `realtime_bridge.py` - OpenAI Realtime API ↔ PipeWire SCO bridge
- `ai_call.py` - CLI for AI-powered phone calls
- `make_call.sh` - Full call pipeline: dial, play audio, record, hang up (with retries)
- `start_bluetooth.sh` - Initialize bluetooth audio stack
- `claude_call.py` - Claude voice calls (Whisper STT + Claude CLI + OpenAI TTS)
- `mcp_server.py` - MCP server exposing all robocall tools (12 tools)
- `tests/` - Test suite (pytest)
- `docs/devlog/` - Development logs

---

## Full System Architecture (for new developers)

### High-Level Diagram
```
┌─────────────────────────────────────────────────────────────────────┐
│                         Linux PC (buzastation)                       │
│                                                                     │
│  ┌──────────┐    ┌──────────────┐    ┌──────────────────────────┐  │
│  │ MCP      │    │ ai_call.py   │    │ claude_call.py           │  │
│  │ Server   │───→│ (Realtime)   │    │ (Whisper+Claude+TTS)     │  │
│  │ 12 tools │    └──────┬───────┘    └──────────┬───────────────┘  │
│  └──────────┘           │                       │                   │
│                    ┌────┴────┐            ┌─────┴─────┐            │
│                    │Realtime │            │ Silero VAD│            │
│                    │ Bridge  │            │ Whisper   │            │
│                    │(WS↔SCO)│            │ Claude CLI│            │
│                    └────┬────┘            │ OpenAI TTS│            │
│                         │                 └─────┬─────┘            │
│                    ┌────┴─────────────────────────┴────┐           │
│                    │         robocall.py SDK            │           │
│                    │  (Robocall, Call, SCO, DTMF)      │           │
│                    └────┬──────────────────┬───────────┘           │
│                         │                  │                       │
│                    ┌────┴────┐        ┌────┴────┐                  │
│                    │PipeWire │        │   ADB   │                  │
│                    │ SCO     │        │Wireless │                  │
│                    │ Nodes   │        │         │                  │
│                    └────┬────┘        └────┬────┘                  │
│                         │                  │                       │
│  ┌──────────────────────┴──────────────────┴───────────────────┐  │
│  │              Bluetooth HFP (mSBC 16kHz)                      │  │
│  │         MAC: 64:A2:F9:B8:21:94 ↔ buzastation                │  │
│  └──────────────────────┬──────────────────────────────────────┘  │
│                         │                                         │
└─────────────────────────┼─────────────────────────────────────────┘
                          │ Bluetooth + WiFi
                 ┌────────┴────────┐
                 │  OnePlus 6T     │
                 │  Android 11     │
                 │  SIM1: stc ksa  │
                 │  IP: 192.168.0.29│
                 └────────┬────────┘
                          │ Cellular
                    ┌─────┴─────┐
                    │  Phone    │
                    │  Network  │
                    └───────────┘
```

### Data Flow: OpenAI Realtime Mode (`ai_call.py`)
```
Phone caller's voice
  → Cellular network → OnePlus 6T
  → Bluetooth HFP (mSBC 16kHz)
  → PipeWire SCO source node
  → pw-record stdout (raw PCM 16kHz s16le, 10ms chunks)
  → Python: resample 16kHz → 24kHz (audioop.ratecv)
  → Base64 encode → WebSocket input_audio_buffer.append
  → OpenAI Realtime API (GPT-4o-realtime / gpt-realtime-1.5)
  → WebSocket response.audio.delta (base64 PCM 24kHz)
  → Python: base64 decode → resample 24kHz → 16kHz
  → pw-play stdin → PipeWire SCO sink → Bluetooth → Phone → Caller hears AI
```

### Data Flow: Claude Mode (`claude_call.py`)
```
Phone caller's voice
  → Same Bluetooth/PipeWire path as above
  → pw-record stdout → Silero VAD (30ms chunks, detects speech boundaries)
  → On end-of-utterance: accumulated PCM → WAV → OpenAI Whisper API (STT)
  → Transcript text → Claude CLI (claude -p --stream-json, streaming tokens)
  → Sentence-by-sentence as tokens arrive → OpenAI TTS API (streaming PCM)
  → Resample 24kHz → 16kHz → pw-play stdin → Bluetooth → Caller hears AI
```

### Key Design Decisions & Lessons Learned

#### What worked well
- **PipeWire SCO nodes with stdin/stdout streaming** — `pw-play -` and `pw-record -` accept raw PCM via pipes, enabling real-time bidirectional audio without any audio libraries (no PyAudio, sounddevice, etc.)
- **Preconnecting WebSocket during call setup** — OpenAI WS connection happens while waiting for callee to answer, saving ~1.5s
- **Server-side VAD** (OpenAI Realtime) — eliminates local VAD complexity for the realtime mode
- **Sentence-by-sentence TTS** — start playing first sentence while LLM still generating rest
- **`prompt_context.md`** — single file for persistent context (address, preferences) read at every call start

#### What didn't work / failed experiments
- **pactl/PulseAudio** (`call.py` original) — HFP SCO nodes are PipeWire Streams, not PulseAudio sinks/sources. `pactl list short sinks` doesn't show them. Must use `pw-dump` JSON to discover them.
- **Direct SCO sockets** (`test_sco.py`) — Raw Bluetooth SCO socket programming was unreliable and PipeWire handles the codec negotiation better.
- **Fixed Bluetooth audio routing** — The phone defaults to earpiece, not Bluetooth. Initially tried tapping the UI Bluetooth button via ADB. Turned out the `audio-gateway` profile with `sinks: 0, sources: 0` is **normal when idle** — nodes only appear during active calls.
- **oFono** — Investigated for HFP management but PipeWire's native backend (`bluez5.hfphsp-backend = native`) works without it.
- **`--bare` flag for Claude CLI** — Skips keychain reads, so OAuth auth fails. Can't use it for faster cold starts.

#### Known issues
- **Wireless ADB disconnects** when phone sleeps or changes WiFi. Need to re-run `adb connect <ip>:<port>`. Port changes each time wireless debugging is toggled.
- **Cellular signal (stc ksa)** can be flaky — calls may fail with `OUT_OF_SERVICE`. The SDK retries up to 5 times with 30s delays.
- **SIM 1 is outgoing-only** — cannot receive calls. The `--listen` mode won't work with this SIM.
- **Bluetooth audio quality** — mSBC at 16kHz is telephony-grade. Whisper transcription accuracy suffers compared to desktop microphone quality. Far-field noise reduction helps.
- **`audioop` deprecated** in Python 3.13 — used for 16kHz↔24kHz resampling. Will need a pure-Python fallback or numpy.

### System Configuration (on buzastation)

#### BlueZ
File: `/etc/systemd/system/bluetooth.service.d/override.conf`
```ini
[Service]
ExecStart=
ExecStart=/usr/libexec/bluetooth/bluetoothd --noplugin=hfp-hf,hfp-ag
```
**Why**: BlueZ's internal HFP plugin conflicts with PipeWire's native HFP backend. Both try to register HFP profiles via D-Bus. Disabling BlueZ's plugins lets PipeWire handle HFP.

#### WirePlumber
File: `~/.config/wireplumber/wireplumber.conf.d/50-bluetooth.conf`
```
wireplumber.profiles = {
  main = {
    support.logind = disabled
    monitor.bluez.seat-monitoring = disabled
  }
}

monitor.bluez.properties = {
    bluez5.roles = [ hfp_hf hfp_ag a2dp_sink a2dp_source ]
    bluez5.hfphsp-backend = native
    bluez5.enable-msbc = true
    bluez5.enable-hw-volume = true
}
```
**Why**: `support.logind = disabled` because on headless server, logind reports seat as "closing" which prevents Bluetooth monitor from starting. `native` backend means PipeWire registers HFP profiles directly (not via oFono).

#### Other users' WirePlumber
Other user accounts (sana, hasan, sadia, gdm) run their own WirePlumber instances that can steal HFP registration. Must kill them: `start_bluetooth.sh` handles this.

#### Systemd services
- `robocall-listener.service` (user service) — runs `ai_call.py --listen` at boot
  ```bash
  systemctl --user status robocall-listener
  systemctl --user restart robocall-listener  # after code changes
  journalctl --user -u robocall-listener -f   # view logs
  ```
- `loginctl enable-linger faris` is set so user services survive logout

#### MCP Server
Installed in Claude Code (user scope):
```bash
claude mcp add -s user robocall -- uv run --project /home/faris/robocall python /home/faris/robocall/mcp_server.py
```
Claude Code spawns it on demand via stdio — no persistent daemon needed.

#### API Keys
- `OPENAI_API_KEY` in `~/.env` — used for Realtime API, Whisper STT, TTS
- No `ANTHROPIC_API_KEY` — Claude CLI uses its own OAuth auth
- Keys loaded by `load_api_key()` in both `ai_call.py` and `claude_call.py`

### Startup Sequence (after reboot)
1. `./start_bluetooth.sh` — kills other WirePlumber instances, restarts BlueZ + PipeWire, reconnects phone
2. `adb connect 192.168.0.29:<port>` — reconnect wireless ADB (check port on phone: Settings > Developer Options > Wireless debugging)
3. `systemctl --user start robocall-listener` — starts AI listener (auto-enabled at boot)

### Migration to Proxmox VM
**Use a VM, not LXC container.** Reasons:
- Bluetooth adapter needs USB/PCIe passthrough (not practical in LXC)
- PipeWire needs a proper user session
- HFP profile registration needs raw HCI access

Requirements for the VM:
- USB passthrough for Bluetooth adapter (or PCIe passthrough for onboard)
- Same BlueZ/WirePlumber/PipeWire configuration
- `adb` installed, wireless debugging paired with phone
- Python 3.12 + `uv` for dependency management
- Claude Code CLI installed and authenticated
- `~/.env` with `OPENAI_API_KEY`
