# Voice AI Research: LLM + STT + TTS for Phone Calls

**Date**: 2026-03-22

## Summary

Researched open-source projects and APIs for wrapping LLMs with voice I/O for phone conversations. Covers OpenAI Whisper/Transcribe APIs, TTS streaming, Silero VAD, the Realtime API, and open-source frameworks.

---

## 1. Speech-to-Text Options

### OpenAI Whisper API (`whisper-1`)
- **NOT streaming**: batch-only, upload files up to 25MB
- Endpoint: `POST /v1/audio/transcriptions`
- Formats: mp3, mp4, mpeg, mpga, m4a, wav, webm
- Price: $0.006/minute
- For large files: split into chunks (e.g., 10-min segments), pass previous transcript as `prompt` for context continuity

### OpenAI gpt-4o-transcribe / gpt-4o-mini-transcribe
- Released March 2025, better accuracy (2.46% WER vs Whisper's higher WER)
- Same batch API, NOT streaming
- `gpt-4o-mini-transcribe` recommended for best results
- Supports `stream=True` for SSE transcript events (but NOT for whisper-1)
- Price: same $0.006/min (mini: $0.003/min)

### OpenAI Realtime API (for true streaming)
- True bidirectional audio streaming via WebSocket
- Model: `gpt-realtime` (GA August 2025)
- Built-in VAD with configurable `threshold`, `prefix_padding_ms`, `silence_duration_ms`
- Speech-to-speech: no separate STT/TTS needed
- Price: audio input $0.06/min, audio output $0.24/min (~$0.50/call for 4min user + 1min AI)

### Local/Self-hosted: faster-whisper
- 2-4x faster than OpenAI's original Whisper, 40-60% less VRAM
- Built-in Silero VAD support
- Can run on CPU (smaller models) or GPU
- Free, open source

## 2. Text-to-Speech Options

### OpenAI TTS API
- Models: `tts-1` (low latency), `tts-1-hd` (higher quality), `gpt-4o-mini-tts` (newest)
- **Supports streaming** via chunked transfer encoding
- Endpoint: `POST /v1/audio/speech`
- Formats: mp3, opus, aac, flac, wav, pcm
- For lowest latency: use `wav` or `pcm` (no decode overhead)
- Python streaming pattern:
  ```python
  with client.audio.speech.with_streaming_response.create(
      model="tts-1",
      voice="alloy",
      input="Hello world",
      response_format="pcm",
  ) as response:
      for chunk in response.iter_bytes(1024):
          audio_sink.write(chunk)
  ```

### Local alternatives
- Piper TTS (fast, lightweight)
- Kokoro TTS
- XTTS (Coqui)

## 3. Voice Activity Detection (VAD)

### Silero VAD
- Pre-trained, enterprise-grade, MIT licensed
- Trained on 6000+ languages
- Processes 30ms+ audio chunks in <1ms on single CPU thread
- Supports 8kHz and 16kHz sample rates
- Install: `pip install silero-vad` or `pip install pysilero-vad`
- Usage:
  ```python
  from pysilero_vad import SileroVoiceActivityDetector
  vad = SileroVoiceActivityDetector()
  if vad(audio_bytes) >= 0.5:
      print("Speech detected")
  ```

## 4. Chunking Strategy for Low-Latency Voice Conversations

### DIY Pipeline (STT + LLM + TTS separate)
1. **Capture audio** from mic/phone in small chunks (e.g., 30-100ms)
2. **Run Silero VAD** on each chunk to detect speech boundaries
3. **On silence detected** (end of utterance): send accumulated audio to Whisper/transcribe API
4. **Stream LLM response** token by token
5. **Stream TTS** - start speaking first sentence while LLM still generates rest
6. **Interrupt handling** - if user speaks during TTS playback, stop and process new input

### Key latency optimization
- Don't wait for full LLM response before starting TTS
- Send partial text (sentence-level) to TTS as LLM streams
- Use PCM/WAV format for TTS to avoid decode overhead
- Total round-trip: 500-800ms achievable (per Pipecat benchmarks)

## 5. Open-Source Frameworks

### Pipecat (recommended)
- GitHub: https://github.com/pipecat-ai/pipecat
- Frame-based processing architecture
- Supports: OpenAI, Deepgram, ElevenLabs, local models
- Transport: WebRTC, WebSocket, Twilio
- 500-800ms round-trip latency
- Python, well-documented

### LiveKit Agents
- GitHub: https://github.com/livekit/agents
- Telephony stack for phone calls
- Built-in VAD, STT, LLM, TTS pipeline
- Python SDK

### Bolna
- GitHub: https://github.com/bolna-ai/bolna
- Orchestration platform for voice AI
- Multiple ASR/LLM/TTS provider support

### BentoVoiceAgent
- GitHub: https://github.com/bentoml/BentoVoiceAgent
- Fully open-source models (no OpenAI dependency)
- Twilio integration for phone numbers
- Uses Pipecat internally

### HuggingFace speech-to-speech
- GitHub: https://github.com/huggingface/speech-to-speech
- Modular: Silero VAD + Whisper + LLM + TTS
- Local-first approach

### AVA (Asterisk AI Voice Agent)
- GitHub: https://github.com/hkjarral/Asterisk-AI-Voice-Agent
- Asterisk/FreePBX integration
- Uses Faster Whisper + Piper/Kokoro TTS locally

## 6. Two Architecture Options for This Project

### Option A: OpenAI Realtime API (simplest)
- Single WebSocket connection handles STT + LLM + TTS
- Built-in VAD
- ~$0.50/call
- Requires internet, no local models

### Option B: DIY Pipeline (more control, cheaper at scale)
- Silero VAD (local) -> faster-whisper or OpenAI transcribe API -> Claude/GPT -> OpenAI TTS or local TTS
- More complex but more flexible
- Can mix local and cloud components
- Better for our Bluetooth HFP audio setup (direct PCM access)
