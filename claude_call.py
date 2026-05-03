#!/usr/bin/env python3
"""Voice wrapper for Claude Code over phone calls.

Uses: Silero VAD (local) → OpenAI Whisper (STT) → Claude CLI streaming (LLM) → OpenAI TTS → phone

Usage:
    python claude_call.py +966XXXXXXXXX
    python claude_call.py --listen
    python claude_call.py +966XXXXXXXXX -i "You are a customer service agent for Acme Corp"
"""

import argparse
import asyncio
import io
import json
import logging
import os
import re
import signal
import time
import wave
from datetime import datetime
from pathlib import Path
from typing import Optional

import openai
from pysilero_vad import SileroVoiceActivityDetector

from robocall import Call, Robocall, _adb, _run

log = logging.getLogger("robocall.claude_call")

PHONE_MAC = "64:A2:F9:B8:21:94"
LOGS_DIR = os.path.join(os.path.dirname(__file__), "logs")
SCO_RATE = 16000
CHANNELS = 1
SAMPLE_WIDTH = 2  # s16le

# VAD settings
VAD_CHUNK_MS = 30
VAD_CHUNK_SAMPLES = SCO_RATE * VAD_CHUNK_MS // 1000  # 480
VAD_CHUNK_BYTES = VAD_CHUNK_SAMPLES * SAMPLE_WIDTH  # 960
SPEECH_THRESHOLD = 0.5
SILENCE_AFTER_SPEECH_MS = 600
MIN_SPEECH_MS = 250

# TTS settings
TTS_MODEL = "tts-1"
TTS_VOICE = "alloy"
TTS_SAMPLE_RATE = 24000

# Idle detection
IDLE_WARNING_SECONDS = 30
IDLE_HANGUP_SECONDS = 45

# Backchannel patterns (short utterances to ignore during TTS)
BACKCHANNEL_PATTERNS = [
    r"mm+[- ]?hm+",
    r"uh[- ]?huh",
    r"yeah+",
    r"yep",
    r"ok+",
    r"okay",
    r"right",
    r"sure",
    r"hmm+",
    r"ah+",
    r"oh+",
    r"i see",
    r"أها",
    r"آه",
    r"أوكي",
    r"تمام",
    r"أيوا",
    r"ايوا",
    r"هم+",
]
BACKCHANNEL_RE = [re.compile(rf"^\s*{p}\s*[.!?]*\s*$", re.IGNORECASE) for p in BACKCHANNEL_PATTERNS]

# Filler phrases (pre-synthesized to play while Claude thinks)
FILLER_PHRASES = ["Hmm...", "One moment.", "Let me think."]
FILLER_DELAY_SECONDS = 2.0  # Wait this long before playing filler

PROMPT_CONTEXT_PATH = os.path.join(os.path.dirname(__file__), "prompt_context.md")

DEFAULT_SYSTEM_PROMPT = """\
You are a voice AI assistant on a real phone call via Claude Code.

## Rules
- Respond in the same language the caller uses, it's gonna be either English or Arabic.
- Be concise — 1-3 sentences max. Phone calls should be snappy.
- Be natural and conversational, like a real person. No markdown, no bullet points.
- Write numbers as words (e.g. "twenty three" not "23").
- If you don't understand, ask to repeat.
- When the caller says goodbye, respond with a brief goodbye and add [END_CALL] at the end.
- If the caller asks you to press phone buttons, respond with [DTMF:digits] (e.g. [DTMF:1234#]).

## Your owner's context
{owner_context}

## Task-specific instructions
{task_instructions}
"""

DEFAULT_TASK = "No specific task. Help the caller with whatever they need."


def _load_prompt_context() -> str:
    try:
        return Path(PROMPT_CONTEXT_PATH).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "No additional context provided."


def load_api_key() -> str:
    key = os.environ.get("OPENAI_API_KEY")
    if key:
        return key
    env_file = Path.home() / ".env"
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            line = line.strip()
            if line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == "OPENAI_API_KEY":
                v = v.strip().strip("\"'")
                os.environ["OPENAI_API_KEY"] = v
                return v
    return ""


def build_system_prompt(task_instructions: str = "") -> str:
    return DEFAULT_SYSTEM_PROMPT.format(
        owner_context=_load_prompt_context(),
        task_instructions=task_instructions or DEFAULT_TASK,
    )


def pcm_to_wav_bytes(pcm_data: bytes, rate: int = SCO_RATE) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(rate)
        wf.writeframes(pcm_data)
    return buf.getvalue()


def resample_24k_to_16k_simple(data: bytes) -> bytes:
    import audioop

    resampled, _ = audioop.ratecv(data, SAMPLE_WIDTH, CHANNELS, TTS_SAMPLE_RATE, SCO_RATE, None)
    return resampled


def is_backchannel(text: str) -> bool:
    """Check if text is a backchannel utterance (mm-hmm, yeah, etc.)."""
    cleaned = text.strip()
    if len(cleaned.split()) > 3:
        return False
    return any(p.match(cleaned) for p in BACKCHANNEL_RE)


class ClaudeVoiceBridge:
    """Bridges phone audio with Claude via Whisper STT + streaming Claude CLI + OpenAI TTS."""

    def __init__(
        self,
        sco_sink: str,
        sco_source: str,
        system_prompt: str,
        openai_api_key: str,
        tts_voice: str = TTS_VOICE,
        direction: str = "incoming",
    ):
        self.sco_sink = sco_sink
        self.sco_source = sco_source
        self.system_prompt = system_prompt
        self.tts_voice = tts_voice
        self.direction = direction

        self._oai = openai.OpenAI(api_key=openai_api_key)
        self._vad = SileroVoiceActivityDetector()

        self._record_proc: Optional[asyncio.subprocess.Process] = None
        self._play_proc: Optional[asyncio.subprocess.Process] = None
        self._running = False
        self._speaking = False
        self._interrupted = False
        self._last_activity = time.time()
        self._sentences_spoken = 0

        self.conversation: list[dict] = []
        self.on_conversation_done: Optional[callable] = None
        self._conversation_done = False

        # Per-call logging
        self._call_dir: Optional[str] = None
        self._transcript_file = None
        self._caller_audio: bytearray = bytearray()
        self._ai_audio: bytearray = bytearray()
        self._filler_audio: Optional[bytes] = None

    def _ensure_call_dir(self):
        if not self._call_dir:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            self._call_dir = os.path.join(LOGS_DIR, f"{ts}_{self.direction}_claude")
            os.makedirs(self._call_dir, exist_ok=True)
            log.info(f"Call log dir: {self._call_dir}")

    def _log_transcript(self, role: str, text: str):
        self._ensure_call_dir()
        if not self._transcript_file:
            path = os.path.join(self._call_dir, "transcript.log")
            self._transcript_file = open(path, "a", encoding="utf-8")  # noqa: SIM115
            self._transcript_file.write(f"# Claude voice call ({self.direction}) {datetime.now().isoformat()}\n\n")
        ts = datetime.now().strftime("%H:%M:%S")
        prefix = "USER" if role == "user" else "AI"
        self._transcript_file.write(f"[{ts}] [{prefix}] {text}\n")
        self._transcript_file.flush()

    async def _disconnect_loopback(self):
        """Disconnect PipeWire loopback links between SCO source→sink to prevent echo."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "pw-link",
                "-l",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            if proc.returncode != 0:
                return

            current_output = None
            for line in stdout.decode().splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("|->"):
                    target = stripped[3:].strip()
                    if current_output and self.sco_source in current_output and self.sco_sink in target:
                        dp = await asyncio.create_subprocess_exec(
                            "pw-link",
                            "-d",
                            current_output,
                            target,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                        )
                        await dp.communicate()
                        log.info(f"Removed echo loopback: {current_output} -> {target}")
                else:
                    current_output = stripped
        except Exception as e:
            log.debug(f"Loopback check: {e}")

    async def start(self):
        if self._running:
            return

        log.info("Starting Claude voice bridge...")

        self._record_proc = await asyncio.create_subprocess_exec(
            "pw-record",
            "--raw",
            f"--target={self.sco_source}",
            f"--rate={SCO_RATE}",
            f"--channels={CHANNELS}",
            "--format=s16",
            "-",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._play_proc = await asyncio.create_subprocess_exec(
            "pw-play",
            "--raw",
            f"--target={self.sco_sink}",
            f"--rate={SCO_RATE}",
            f"--channels={CHANNELS}",
            "--format=s16",
            "--latency=10ms",
            "-",
            stdin=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        # Disconnect any PipeWire loopback between SCO source and sink (echo prevention)
        await self._disconnect_loopback()

        self._running = True
        self._last_activity = time.time()

        # Pre-synthesize filler audio in background
        asyncio.create_task(self._presync_filler())

        log.info("Claude voice bridge running")

    async def stop(self):
        if not self._running:
            return
        log.info("Stopping Claude voice bridge...")
        self._running = False

        for proc, name in [(self._record_proc, "pw-record"), (self._play_proc, "pw-play")]:
            if proc and proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=3)
                except asyncio.TimeoutError:
                    proc.kill()
                log.info(f"{name} stopped")

        self._record_proc = None
        self._play_proc = None
        self._save_call_logs()
        log.info("Claude voice bridge stopped")

    def _save_call_logs(self):
        self._ensure_call_dir()
        if self._caller_audio:
            path = os.path.join(self._call_dir, "caller.wav")
            self._write_wav(path, bytes(self._caller_audio))
            log.info(f"Caller audio saved: {path} ({len(self._caller_audio) / (SCO_RATE * SAMPLE_WIDTH):.1f}s)")
        if self._ai_audio:
            path = os.path.join(self._call_dir, "ai.wav")
            self._write_wav(path, bytes(self._ai_audio))
            log.info(f"AI audio saved: {path} ({len(self._ai_audio) / (SCO_RATE * SAMPLE_WIDTH):.1f}s)")
        if self._transcript_file:
            self._transcript_file.write(f"\n# Call ended {datetime.now().isoformat()}\n")
            self._transcript_file.close()
            self._transcript_file = None

    @staticmethod
    def _write_wav(path: str, pcm_data: bytes):
        with wave.open(path, "wb") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(SAMPLE_WIDTH)
            wf.setframerate(SCO_RATE)
            wf.writeframes(pcm_data)

    async def run(self):
        """Main loop: listen → transcribe → stream response → speak."""
        # Start idle detection in background
        idle_task = asyncio.create_task(self._idle_monitor())

        try:
            while self._running:
                pcm_data = await self._capture_utterance()
                if not pcm_data or not self._running:
                    break

                self._last_activity = time.time()

                duration_ms = len(pcm_data) / (SCO_RATE * SAMPLE_WIDTH) * 1000
                if duration_ms < MIN_SPEECH_MS:
                    continue

                # Transcribe
                transcript = await self._transcribe(pcm_data)
                if not transcript or not transcript.strip():
                    continue

                # Backchannel detection — ignore "mm-hmm" etc. during TTS
                if self._speaking and is_backchannel(transcript):
                    log.debug(f"Ignoring backchannel: {transcript}")
                    continue

                log.info(f"User: {transcript}")
                self._log_transcript("user", transcript)
                self.conversation.append({"role": "user", "content": transcript})
                self._last_activity = time.time()

                # Stream Claude response + TTS
                await self._stream_response_and_speak()

        finally:
            idle_task.cancel()
            try:
                await idle_task
            except asyncio.CancelledError:
                pass

    async def _idle_monitor(self):
        """Monitor for idle (no speech) and send keepalive or hangup."""
        warned = False
        try:
            while self._running:
                await asyncio.sleep(5)
                idle = time.time() - self._last_activity

                if idle > IDLE_HANGUP_SECONDS:
                    log.info("Idle timeout — hanging up")
                    await self._speak_text("Goodbye, it seems like you're no longer there.")
                    self._conversation_done = True
                    self._running = False
                    if self.on_conversation_done:
                        self.on_conversation_done()
                    return

                if idle > IDLE_WARNING_SECONDS and not warned:
                    log.info("Idle warning — asking if still there")
                    await self._speak_text("Are you still there?")
                    warned = True

                if idle < IDLE_WARNING_SECONDS:
                    warned = False

        except asyncio.CancelledError:
            pass

    async def _presync_filler(self):
        """Pre-synthesize filler audio for low-latency playback."""
        try:
            self._filler_audio = await self._tts_to_pcm(FILLER_PHRASES[0])
            log.debug("Filler audio pre-synthesized")
        except Exception as e:
            log.debug(f"Filler pre-synthesis failed: {e}")

    async def _capture_utterance(self) -> Optional[bytes]:
        """Capture audio until end-of-utterance (speech followed by silence)."""
        audio_buffer = bytearray()
        speech_started = False
        silence_chunks = 0
        silence_threshold = SILENCE_AFTER_SPEECH_MS // VAD_CHUNK_MS

        while self._running:
            chunk = await self._record_proc.stdout.read(VAD_CHUNK_BYTES)
            if not chunk:
                return None

            # Always record caller audio
            self._caller_audio.extend(chunk)

            is_speech = self._vad(chunk) >= SPEECH_THRESHOLD

            if is_speech:
                if not speech_started:
                    speech_started = True
                    if self._speaking:
                        self._interrupted = True
                        log.debug("User interrupted TTS")
                silence_chunks = 0
                audio_buffer.extend(chunk)
            elif speech_started:
                silence_chunks += 1
                audio_buffer.extend(chunk)
                if silence_chunks >= silence_threshold:
                    return bytes(audio_buffer)

        return None

    async def _transcribe(self, pcm_data: bytes) -> str:
        wav_data = pcm_to_wav_bytes(pcm_data)
        loop = asyncio.get_event_loop()
        try:
            result = await loop.run_in_executor(
                None,
                lambda: self._oai.audio.transcriptions.create(
                    model="gpt-4o-transcribe",
                    file=("audio.wav", wav_data, "audio/wav"),
                ),
            )
            return result.text
        except Exception as e:
            log.error(f"Transcription error: {e}")
            return ""

    async def _stream_response_and_speak(self):
        """Stream Claude response via CLI and TTS each sentence as it arrives."""
        prompt = self._build_prompt()

        # Start Claude CLI with streaming JSON output
        claude_proc = await asyncio.create_subprocess_exec(
            "claude",
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )

        full_response = ""
        sentence_buffer = ""
        self._speaking = True
        self._interrupted = False
        self._sentences_spoken = 0
        filler_task = None

        # Start filler timer — play filler audio if Claude takes too long
        if self._filler_audio:
            filler_task = asyncio.create_task(self._play_filler_after_delay())

        try:
            while True:
                line = await claude_proc.stdout.readline()
                if not line:
                    break

                try:
                    event = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue

                # Extract text deltas from stream events
                if event.get("type") == "stream_event":
                    inner = event.get("event", {})
                    if inner.get("type") == "content_block_delta":
                        delta = inner.get("delta", {})
                        if delta.get("type") == "text_delta":
                            text = delta.get("text", "")
                            if text:
                                full_response += text
                                sentence_buffer += text

                                # Check for sentence boundaries
                                sentences = re.split(r"(?<=[.!?،؟])\s+", sentence_buffer)
                                if len(sentences) > 1:
                                    # All but last are complete sentences
                                    for sent in sentences[:-1]:
                                        sent = sent.strip()
                                        if sent and not self._interrupted:
                                            # Cancel filler if we're about to speak real content
                                            if filler_task and not filler_task.done():
                                                filler_task.cancel()
                                                filler_task = None
                                            await self._speak_text(sent)
                                            self._sentences_spoken += 1
                                    sentence_buffer = sentences[-1]

                elif event.get("type") == "result":
                    break

                if self._interrupted:
                    break

        except Exception as e:
            log.error(f"Claude streaming error: {e}")
        finally:
            if filler_task and not filler_task.done():
                filler_task.cancel()

            # Speak any remaining text in buffer
            remaining = sentence_buffer.strip()
            if remaining and not self._interrupted:
                await self._speak_text(remaining)
                self._sentences_spoken += 1

            self._speaking = False

            # Wait for claude process to finish
            try:
                await asyncio.wait_for(claude_proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                claude_proc.kill()

        # Process the full response
        clean_response = full_response.replace("[END_CALL]", "").strip()
        clean_response = re.sub(r"\[DTMF:[0-9*#]+\]", "", clean_response).strip()

        # Transcript accuracy: if interrupted, record only what was actually spoken
        if self._interrupted and self._sentences_spoken > 0:
            sentences = re.split(r"(?<=[.!?،؟])\s+", clean_response)
            actually_spoken = " ".join(sentences[: self._sentences_spoken])
            if actually_spoken:
                log.info(f"AI (interrupted after {self._sentences_spoken} sentences): {actually_spoken}")
                self._log_transcript("assistant", f"{actually_spoken} [interrupted]")
                self.conversation.append({"role": "assistant", "content": actually_spoken})
        elif clean_response:
            log.info(f"AI: {clean_response}")
            self._log_transcript("assistant", clean_response)
            self.conversation.append({"role": "assistant", "content": clean_response})

        # Handle DTMF
        for digits in re.findall(r"\[DTMF:([0-9*#]+)\]", full_response):
            log.info(f"Sending DTMF: {digits}")
            await asyncio.get_event_loop().run_in_executor(None, lambda d=digits: Call.send_dtmf(d))

        # Handle end-call
        if "[END_CALL]" in full_response:
            log.info("Claude signaled end of call")
            self._conversation_done = True
            self._running = False
            if self.on_conversation_done:
                self.on_conversation_done()

        self._last_activity = time.time()

    async def _play_filler_after_delay(self):
        """Wait, then play filler audio if still waiting for Claude."""
        try:
            await asyncio.sleep(FILLER_DELAY_SECONDS)
            if self._speaking and not self._interrupted and self._filler_audio:
                log.debug("Playing filler audio")
                if self._play_proc and self._play_proc.stdin:
                    self._play_proc.stdin.write(self._filler_audio)
                    await self._play_proc.stdin.drain()
        except asyncio.CancelledError:
            pass

    async def _speak_text(self, text: str):
        """Convert text to speech and play."""
        if self._interrupted or not self._running:
            return
        pcm = await self._tts_to_pcm(text)
        if pcm and self._play_proc and self._play_proc.stdin and not self._interrupted:
            self._ai_audio.extend(pcm)
            self._play_proc.stdin.write(pcm)
            await self._play_proc.stdin.drain()

    async def _tts_to_pcm(self, text: str) -> Optional[bytes]:
        loop = asyncio.get_event_loop()

        def _generate():
            chunks = []
            with self._oai.audio.speech.with_streaming_response.create(
                model=TTS_MODEL,
                voice=self.tts_voice,
                input=text,
                response_format="pcm",
            ) as response:
                for chunk in response.iter_bytes(4096):
                    chunks.append(chunk)
            return resample_24k_to_16k_simple(b"".join(chunks))

        try:
            return await loop.run_in_executor(None, _generate)
        except Exception as e:
            log.error(f"TTS error: {e}")
            return None

    def _build_prompt(self) -> str:
        parts = []
        for msg in self.conversation:
            role = "User" if msg["role"] == "user" else "Assistant"
            parts.append(f"{role}: {msg['content']}")

        conversation_text = "\n".join(parts)
        return (
            f"You are in a live phone call. Here is the conversation so far:\n\n"
            f"{conversation_text}\n\n"
            f"Respond as the Assistant. Be concise (1-3 sentences), natural, same language as user.\n"
            f"No markdown, no bullet points, no numbered lists. Write numbers as words.\n"
            f"If the user said goodbye, add [END_CALL] at the end.\n"
            f"If you need to press phone buttons, add [DTMF:digits].\n\n"
            f"System prompt:\n{self.system_prompt}\n\n"
            f"Your response (just the text, no prefix):"
        )


# === CLI helpers (unchanged) ===


def find_sco_nodes():
    import json as _json

    mac_underscored = PHONE_MAC.replace(":", "_")
    result = _run(["pw-dump"], timeout=5)
    try:
        data = _json.loads(result.stdout)
    except Exception:
        return None, None
    sink = source = None
    for obj in data:
        props = obj.get("info", {}).get("props", {})
        factory = props.get("factory.name", "")
        node_name = props.get("node.name", "")
        if factory == "api.bluez5.sco.sink" and mac_underscored in node_name:
            sink = node_name
        elif factory == "api.bluez5.sco.source" and mac_underscored in node_name:
            source = node_name
    return sink, source


def detect_incoming_call():
    try:
        dump = _adb("shell", "dumpsys telecom", timeout=5)
    except Exception:
        return None
    if "Ringing calls:" not in dump:
        return None
    section = dump.split("Ringing calls:")[1].split("\n")
    for line in section[:5]:
        match = re.search(r"TC@(\d+)", line)
        if match:
            tc_id = match.group(0)
            call_match = re.search(rf"Call {tc_id}:\s*\{{(.*?)\}}", dump, re.DOTALL)
            if call_match:
                num_match = re.search(r"tel:(\+?\d+)", call_match.group(1))
                return num_match.group(1) if num_match else "unknown"
    return None


def answer_call():
    try:
        _adb("shell", "input keyevent 79")
        return True
    except Exception:
        return False


def wait_for_sco(timeout=15):
    for _ in range(timeout):
        sink, source = find_sco_nodes()
        if sink and source:
            return sink, source
        time.sleep(1)
    return None, None


async def run_outgoing(args):
    api_key = load_api_key()
    rc = Robocall()

    print(f"ADB: {'OK' if rc.check_adb() else 'NOT CONNECTED'}")
    print(f"Bluetooth: {'OK' if rc.check_bluetooth() else 'NOT CONNECTED'}")
    if not rc.check_adb() or not rc.check_bluetooth():
        return

    system_prompt = build_system_prompt(args.instructions or "")

    print(f"\nCalling {args.number}...")
    call = await asyncio.get_event_loop().run_in_executor(None, lambda: rc.call(to=args.number, timeout=args.timeout))
    print(f"Call connected: {call}")

    bridge = ClaudeVoiceBridge(
        sco_sink=call.sco_nodes.sink,
        sco_source=call.sco_nodes.source,
        system_prompt=system_prompt,
        openai_api_key=api_key,
        tts_voice=args.voice,
        direction="outgoing",
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: stop_event.set())
    bridge.on_conversation_done = lambda: stop_event.set()

    try:
        await bridge.start()
        print("Claude voice call started. Press Ctrl+C to stop.\n")
        run_task = asyncio.create_task(bridge.run())
        await asyncio.wait(
            [run_task, asyncio.create_task(stop_event.wait())],
            timeout=args.max_duration,
            return_when=asyncio.FIRST_COMPLETED,
        )
    finally:
        if bridge._conversation_done:
            await asyncio.sleep(2)
        await bridge.stop()
        call.hangup()
        _print_summary(bridge, call.duration)


async def run_listen(args):
    api_key = load_api_key()
    rc = Robocall()

    if not rc.check_adb() or not rc.check_bluetooth():
        print("ERROR: ADB or Bluetooth not connected")
        return

    print("\nListening for incoming calls (Claude mode)... Ctrl+C to stop\n")
    stop = False

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, lambda: setattr(stop, "__bool__", lambda: True) or None)

    system_prompt = build_system_prompt(args.instructions or "")

    while not stop:
        caller = detect_incoming_call()
        if caller:
            log.info(f"Incoming call from {caller}!")
            if not answer_call():
                await asyncio.sleep(5)
                continue

            sink, source = wait_for_sco()
            if not sink or not source:
                _adb("shell", "input keyevent KEYCODE_ENDCALL")
                await asyncio.sleep(2)
                continue

            bridge = ClaudeVoiceBridge(
                sco_sink=sink,
                sco_source=source,
                system_prompt=system_prompt,
                openai_api_key=api_key,
                tts_voice=args.voice,
                direction="incoming",
            )
            stop_event = asyncio.Event()
            bridge.on_conversation_done = lambda: stop_event.set()

            try:
                await bridge.start()
                run_task = asyncio.create_task(bridge.run())
                await asyncio.wait(
                    [run_task, asyncio.create_task(stop_event.wait())],
                    timeout=args.max_duration,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                if bridge._conversation_done:
                    await asyncio.sleep(2)
                await bridge.stop()
                _adb("shell", "input keyevent KEYCODE_ENDCALL")
                _print_summary(bridge, None)

            print("\nListening for incoming calls...\n")

        await asyncio.sleep(2)


def _print_summary(bridge, duration):
    if duration:
        print(f"\nCall ended. Duration: {duration:.1f}s")
    else:
        print("\nCall ended.")
    if bridge.conversation:
        print("\n=== Transcript ===")
        for msg in bridge.conversation:
            prefix = "USER" if msg["role"] == "user" else "AI"
            print(f"  [{prefix}] {msg['content']}")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    parser = argparse.ArgumentParser(
        description="Voice call with Claude (Whisper STT + Claude CLI streaming + OpenAI TTS)"
    )
    parser.add_argument("number", nargs="?", default=None, help="Phone number (E.164)")
    parser.add_argument("--listen", action="store_true", help="Listen for incoming calls")
    parser.add_argument("-i", "--instructions", default=None, help="Task-specific instructions")
    parser.add_argument("--voice", default="alloy", help="TTS voice")
    parser.add_argument("--timeout", type=int, default=90, help="Call answer timeout")
    parser.add_argument("--max-duration", type=float, default=300, help="Max call duration (seconds)")
    args = parser.parse_args()

    if not args.number and not args.listen:
        parser.error("Provide a number or use --listen")

    if args.listen:
        asyncio.run(run_listen(args))
    else:
        asyncio.run(run_outgoing(args))


if __name__ == "__main__":
    main()
