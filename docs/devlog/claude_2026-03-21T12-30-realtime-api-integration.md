# OpenAI Realtime API Voice Agent Integration

**Date**: 2026-03-21
**Status**: Working end-to-end. Live test call successful.

## What Was Built

Real-time AI voice conversation over phone calls using OpenAI Realtime API + Bluetooth HFP.

### Architecture
```
Callee voice → BT HFP (16kHz) → pw-record stdout → resample 16→24kHz → base64 → WebSocket → OpenAI
OpenAI → WebSocket → base64 decode → resample 24→16kHz → pw-play stdin → BT HFP → Callee hears AI
```

### Key Design Decisions
- **Raw WebSocket** instead of `openai` SDK — simpler, fewer dependencies
- **pw-play/pw-record with `-`** for stdin/stdout streaming — no need for PyAudio or other audio libs
- **`audioop.ratecv()`** for resampling 16kHz↔24kHz — zero external deps, works in Python 3.12
- **Server-side VAD** for turn detection — OpenAI handles when user starts/stops speaking
- **Barge-in support** — clears playback buffer when user interrupts

### Files Created/Modified
- `realtime_bridge.py` — Core bridge module (RealtimeBridge class)
- `ai_call.py` — Standalone CLI for AI calls
- `robocall.py` — Added `start_ai_conversation()` method to Call class
- `tests/realtime_bridge_test.py` — 13 unit tests
- `pyproject.toml` — Project setup with uv + ruff

## Live Test Results

- Called +966505501494
- AI spoke Arabic, callee heard AI clearly
- AI heard callee and responded contextually
- Transcript captured (user + AI turns)
- Call duration: 68.8s
- Barge-in working (VAD detects speech start)

## Usage
```bash
# Basic AI call in Arabic
uv run python ai_call.py +966505501494

# Custom instructions and voice
uv run python ai_call.py +966505501494 -i "أنت وكيل خدمة عملاء" --voice coral

# With max duration
uv run python ai_call.py +966505501494 --max-duration 120
```

## Known Issues
- User speech transcription not always accurate (Bluetooth audio quality)
- Signal retries needed (mobily1 SIM is flaky)
- `audioop` deprecated in Python 3.13 — will need pure-Python resampler
