# Analysis: whatsapp-claude-bridge

**Date**: 2026-03-23
**Repo**: https://github.com/jayshapiro/whatsapp-claude-bridge
**Cloned to**: `/home/faris/robocall/tmp/whatsapp-claude-bridge`

## Summary

Analyzed the full source of jayshapiro/whatsapp-claude-bridge to understand its voice architecture for potential patterns to adopt in our `claude_call.py` voice wrapper.

## Key Findings

### Architecture Overview
- Text: WhatsApp -> Twilio webhook -> FastAPI -> Claude API -> Twilio reply
- Voice: Phone call -> Twilio ConversationRelay (STT/TTS in cloud) -> WebSocket -> FastAPI -> Claude API -> WebSocket -> TTS
- **Twilio ConversationRelay handles ALL audio** - the bridge only deals with text over WebSocket

### STT: Twilio cloud-side, NOT self-hosted
- Twilio's ConversationRelay does STT in the cloud before sending text to the WebSocket
- The bridge never touches raw audio for voice calls
- For WhatsApp voice messages: ElevenLabs MCP tool transcribes

### TTS: ElevenLabs via ConversationRelay, NOT self-hosted
- TTS is configured in TwiML: `ttsProvider="ElevenLabs"` with voice ID `Fahco4VZzobUeiPqni1S`
- Bridge sends text back over WebSocket, Twilio/ElevenLabs converts to speech
- No local TTS at all

### VAD: Twilio handles it
- No VAD in the bridge code - Twilio ConversationRelay handles voice activity detection
- Bridge receives `prompt` messages with `voicePrompt` text and a `last` flag

### Conversation History
- Text: SQLite via SQLModel, with Conversation and Message tables
- Voice: In-memory only (VoiceSession.messages list), capped at 20 messages, no persistence
- Separate histories for text and voice (no cross-modality context sharing)

### Interruptions/Barge-in
- TwiML has `interruptible="true"` - Twilio handles audio interruption
- Bridge receives `interrupt` message type with `utteranceUntilInterrupt`
- But the bridge just logs it and does nothing with it - no cancellation of in-flight Claude requests

### Claude Response Streaming
- **NOT streaming** - uses `client.messages.create()` (non-streaming), waits for full response
- Then splits the complete response into sentence chunks for TTS pacing
- Sentence splitting via regex: `re.split(r'(?<=[.!?])\s+', text)`

### Latency "Optimizations"
- Sentence-by-sentence sending to WebSocket for incremental TTS
- "Let me look that up" hold message when tools are called
- 5 tool-turn limit per voice exchange
- Tool results truncated to 2000 chars for voice
- But fundamentally: 2-5 second latency per exchange (their own estimate)

### What's NOT There (important for us)
- No streaming from Claude (full response wait)
- No local audio processing
- No real VAD
- No interruption handling (just logging)
- No latency-optimized TTS (relies entirely on Twilio/ElevenLabs cloud)
- Voice sessions are completely isolated from text sessions

## Relevance to Our Project

This bridge is fundamentally different from what we need. It offloads ALL audio to Twilio's cloud infrastructure. For our ADB+Bluetooth HFP setup, we handle audio locally, so we need:
- Local VAD (e.g., silero-vad or webrtcvad)
- Local or API-based STT (Whisper, Deepgram, etc.)
- Streaming Claude responses with incremental TTS
- Proper interruption handling that cancels in-flight requests

The sentence-chunking pattern for TTS pacing is worth adopting. The tool architecture (BaseTool ABC) is clean. The conversation history management with proper tool_result grouping is well done.
