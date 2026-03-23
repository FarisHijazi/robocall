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
- SIM 2 disabled — calls go directly through SIM 1 (mobily1), no SIM picker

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
- SIM signal (mobily1) is flaky — scripts must retry with 30s waits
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
