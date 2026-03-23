# Voice Wrapper Improvements

**Date**: 2026-03-23

## Implemented (from vocode-core analysis)

1. **Streaming Claude responses** — Uses `claude -p --output-format stream-json --verbose --include-partial-messages` to get token-by-token output. TTS starts on first complete sentence while Claude is still generating.

2. **Filler audio** — Pre-synthesizes "Hmm..." on call start. Plays it after 2s of silence while waiting for Claude. Cancelled if real response arrives first.

3. **Backchannel detection** — Short utterances like "mm-hmm", "yeah", "أها", "تمام" are ignored during TTS playback to prevent false interrupts. Pattern-based matching for EN/AR backchannels.

4. **Idle detection** — After 30s of no speech, asks "Are you still there?". After 45s, says goodbye and hangs up.

5. **Interrupted transcript accuracy** — When user interrupts mid-response, only the sentences that were actually spoken are recorded in the transcript (with [interrupted] marker).

## TODO: Dynamic endpointing (speed-aware)

From vocode-core's `SpeedManager` pattern:
- Track user's words-per-minute (WPM) from transcriptions
- Adjust `SILENCE_AFTER_SPEECH_MS` dynamically:
  - Fast speaker (>200 WPM): reduce to ~400ms
  - Normal speaker (~150 WPM): keep at 600ms
  - Slow speaker (<100 WPM): increase to ~800ms
- This reduces false end-of-utterance detection for slow speakers
  and improves responsiveness for fast speakers
- **Deferred because**: makes debugging harder since thresholds change per-call.
  Implement after the fixed thresholds are well-tested.

### Implementation sketch
```python
class SpeedManager:
    BASE_WPM = 150
    def __init__(self):
        self.wpm_samples = []

    def update(self, transcript: str, duration_ms: float):
        words = len(transcript.split())
        wpm = words / (duration_ms / 60000)
        self.wpm_samples.append(wpm)
        if len(self.wpm_samples) > 10:
            self.wpm_samples.pop(0)

    @property
    def speed_coefficient(self) -> float:
        if not self.wpm_samples:
            return 1.0
        avg = sum(self.wpm_samples) / len(self.wpm_samples)
        return avg / self.BASE_WPM

    @property
    def silence_threshold_ms(self) -> int:
        return int(600 / self.speed_coefficient)
```
