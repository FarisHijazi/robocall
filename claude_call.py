#!/usr/bin/env python3
"""Voice wrapper for Claude Code over phone calls.

Uses: Silero VAD (local) → OpenAI Whisper (STT) → Claude CLI (LLM) → OpenAI TTS → phone
This is an alternative to the OpenAI Realtime API approach — gives full control over
each component and uses Claude as the brain instead of GPT.

Usage:
    # Outgoing call
    python claude_call.py +966XXXXXXXXX

    # Listen for incoming calls
    python claude_call.py --listen

    # Custom system prompt
    python claude_call.py +966XXXXXXXXX -i "You are a customer service agent for Acme Corp"
"""

import argparse
import asyncio
import io
import logging
import os
import re
import signal
import subprocess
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
VAD_CHUNK_MS = 30  # Silero VAD needs 30ms chunks at 16kHz
VAD_CHUNK_SAMPLES = SCO_RATE * VAD_CHUNK_MS // 1000  # 480 samples
VAD_CHUNK_BYTES = VAD_CHUNK_SAMPLES * SAMPLE_WIDTH  # 960 bytes
SPEECH_THRESHOLD = 0.5
SILENCE_AFTER_SPEECH_MS = 600  # ms of silence to trigger end-of-utterance
MIN_SPEECH_MS = 250  # ignore speech shorter than this (noise)

# TTS settings
TTS_MODEL = "tts-1"  # lowest latency
TTS_VOICE = "alloy"
TTS_SAMPLE_RATE = 24000  # OpenAI TTS outputs 24kHz

DEFAULT_SYSTEM_PROMPT = """\
You are a voice AI assistant on a real phone call via Claude Code.

## Rules
- Respond in the same language the caller uses.
- Be concise — 1-3 sentences max per response. Phone calls should be snappy.
- Be natural and conversational.
- If you don't understand, ask to repeat.
- When the caller says goodbye, respond with a brief goodbye and add [END_CALL] at the end.
- If the caller asks you to press phone buttons, respond with [DTMF:digits] (e.g. [DTMF:1234#]).

## Task-specific instructions
{task_instructions}
"""

DEFAULT_TASK = "No specific task. Help the caller with whatever they need."


def load_api_key() -> str:
    """Load OPENAI_API_KEY from environment or ~/.env."""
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
        task_instructions=task_instructions or DEFAULT_TASK
    )


def pcm_to_wav_bytes(pcm_data: bytes, rate: int = SCO_RATE) -> bytes:
    """Wrap raw PCM data in a WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(rate)
        wf.writeframes(pcm_data)
    return buf.getvalue()


def resample_24k_to_16k_simple(data: bytes) -> bytes:
    """Simple resample from 24kHz to 16kHz (ratio 3:2) using linear interpolation."""
    import audioop
    resampled, _ = audioop.ratecv(data, SAMPLE_WIDTH, CHANNELS, TTS_SAMPLE_RATE, SCO_RATE, None)
    return resampled


class ClaudeVoiceBridge:
    """Bridges phone audio with Claude via Whisper STT + OpenAI TTS."""

    def __init__(
        self,
        sco_sink: str,
        sco_source: str,
        system_prompt: str,
        openai_api_key: str,
        tts_voice: str = TTS_VOICE,
    ):
        self.sco_sink = sco_sink
        self.sco_source = sco_source
        self.system_prompt = system_prompt
        self.tts_voice = tts_voice

        self._oai = openai.OpenAI(api_key=openai_api_key)
        self._vad = SileroVoiceActivityDetector()

        self._record_proc: Optional[asyncio.subprocess.Process] = None
        self._play_proc: Optional[asyncio.subprocess.Process] = None
        self._running = False
        self._speaking = False  # True while TTS is playing
        self._interrupted = False  # User spoke during TTS

        self.conversation: list[dict] = []  # {"role": "user"/"assistant", "content": "..."}
        self.on_conversation_done: Optional[callable] = None
        self._conversation_done = False
        self._transcript_file = None

    def _log_transcript(self, role: str, text: str):
        """Write a transcript entry to the log file."""
        if not self._transcript_file:
            os.makedirs(LOGS_DIR, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = os.path.join(LOGS_DIR, f"claude_{ts}.log")
            self._transcript_file = open(path, "a", encoding="utf-8")  # noqa: SIM115
            self._transcript_file.write(f"# Claude voice call started {datetime.now().isoformat()}\n\n")
            log.info(f"Transcript log: {path}")
        ts = datetime.now().strftime("%H:%M:%S")
        prefix = "USER" if role == "user" else "AI"
        self._transcript_file.write(f"[{ts}] [{prefix}] {text}\n")
        self._transcript_file.flush()

    async def start(self):
        """Start the voice bridge."""
        if self._running:
            return

        log.info("Starting Claude voice bridge...")

        self._record_proc = await asyncio.create_subprocess_exec(
            "pw-record", f"--target={self.sco_source}",
            f"--rate={SCO_RATE}", f"--channels={CHANNELS}", "--format=s16", "-",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        log.info(f"pw-record started (PID {self._record_proc.pid})")

        self._play_proc = await asyncio.create_subprocess_exec(
            "pw-play", f"--target={self.sco_sink}",
            f"--rate={SCO_RATE}", f"--channels={CHANNELS}", "--format=s16", "--latency=10ms", "-",
            stdin=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        log.info(f"pw-play started (PID {self._play_proc.pid})")

        self._running = True
        log.info("Claude voice bridge running")

    async def stop(self):
        """Stop the bridge."""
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
        if self._transcript_file:
            self._transcript_file.write(f"\n# Call ended {datetime.now().isoformat()}\n")
            self._transcript_file.close()
            self._transcript_file = None

        log.info("Claude voice bridge stopped")

    async def run(self):
        """Main loop: listen → transcribe → respond → speak."""
        while self._running:
            # 1. Listen for speech and capture utterance
            pcm_data = await self._capture_utterance()
            if not pcm_data or not self._running:
                break

            duration_ms = len(pcm_data) / (SCO_RATE * SAMPLE_WIDTH) * 1000
            if duration_ms < MIN_SPEECH_MS:
                log.debug(f"Ignoring short audio ({duration_ms:.0f}ms)")
                continue

            # 2. Transcribe with Whisper
            transcript = await self._transcribe(pcm_data)
            if not transcript or not transcript.strip():
                continue

            log.info(f"User: {transcript}")
            self._log_transcript("user", transcript)
            self.conversation.append({"role": "user", "content": transcript})

            # 3. Get Claude response
            response = await self._get_claude_response()
            if not response:
                continue

            # Check for end-call signal
            end_call = "[END_CALL]" in response
            clean_response = response.replace("[END_CALL]", "").strip()

            # Check for DTMF
            dtmf_matches = re.findall(r"\[DTMF:([0-9*#]+)\]", clean_response)
            clean_response = re.sub(r"\[DTMF:[0-9*#]+\]", "", clean_response).strip()

            if clean_response:
                log.info(f"AI: {clean_response}")
                self._log_transcript("assistant", clean_response)
                self.conversation.append({"role": "assistant", "content": clean_response})

                # 4. Speak response with TTS (sentence by sentence for low latency)
                await self._speak_response(clean_response)

            # Handle DTMF
            for digits in dtmf_matches:
                log.info(f"Sending DTMF: {digits}")
                await asyncio.get_event_loop().run_in_executor(
                    None, lambda d=digits: Call.send_dtmf(d)
                )

            if end_call:
                log.info("Claude signaled end of call")
                self._conversation_done = True
                self._running = False
                if self.on_conversation_done:
                    self.on_conversation_done()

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

            # Run VAD
            is_speech = self._vad(chunk) >= SPEECH_THRESHOLD

            if is_speech:
                if not speech_started:
                    speech_started = True
                    log.debug("Speech started")
                    # If we were playing TTS, mark as interrupted
                    if self._speaking:
                        self._interrupted = True
                        log.debug("User interrupted TTS")
                silence_chunks = 0
                audio_buffer.extend(chunk)

            elif speech_started:
                silence_chunks += 1
                audio_buffer.extend(chunk)  # Include trailing silence for context

                if silence_chunks >= silence_threshold:
                    log.debug(f"End of utterance ({len(audio_buffer)} bytes)")
                    return bytes(audio_buffer)
            # If no speech yet, just keep listening (discard audio)

        return None

    async def _transcribe(self, pcm_data: bytes) -> str:
        """Transcribe PCM audio using OpenAI Whisper."""
        wav_data = pcm_to_wav_bytes(pcm_data)

        loop = asyncio.get_event_loop()
        try:
            result = await loop.run_in_executor(None, lambda: self._oai.audio.transcriptions.create(
                model="gpt-4o-transcribe",
                file=("audio.wav", wav_data, "audio/wav"),
            ))
            return result.text
        except Exception as e:
            log.error(f"Transcription error: {e}")
            return ""

    async def _get_claude_response(self) -> str:
        """Get a response from Claude via CLI."""
        # Build conversation as a prompt
        prompt_parts = []
        for msg in self.conversation:
            role = "User" if msg["role"] == "user" else "Assistant"
            prompt_parts.append(f"{role}: {msg['content']}")

        conversation_text = "\n".join(prompt_parts)
        full_prompt = f"""You are in a live phone call. Here is the conversation so far:

{conversation_text}

Respond as the Assistant. Remember: be concise (1-3 sentences), natural, same language as user.
If the user said goodbye, add [END_CALL] at the end.
If you need to press phone buttons, add [DTMF:digits].

System prompt:
{self.system_prompt}

Your response (just the text, no "Assistant:" prefix):"""

        loop = asyncio.get_event_loop()
        try:
            result = await loop.run_in_executor(None, lambda: subprocess.run(
                ["claude", "-p", full_prompt],
                capture_output=True, text=True, timeout=30,
            ))
            if result.returncode == 0:
                return result.stdout.strip()
            else:
                log.error(f"Claude CLI error: {result.stderr[:200]}")
                return ""
        except subprocess.TimeoutExpired:
            log.error("Claude CLI timed out")
            return ""
        except Exception as e:
            log.error(f"Claude error: {e}")
            return ""

    async def _speak_response(self, text: str):
        """Convert text to speech and play through phone, sentence by sentence."""
        # Split into sentences for lower latency
        sentences = re.split(r'(?<=[.!?،؟])\s+', text)
        sentences = [s.strip() for s in sentences if s.strip()]

        # If short enough, send as one chunk
        if len(text) < 100 or len(sentences) <= 1:
            sentences = [text]

        self._speaking = True
        self._interrupted = False

        for sentence in sentences:
            if self._interrupted or not self._running:
                log.debug("TTS interrupted, stopping playback")
                break

            try:
                pcm_16k = await self._tts_to_pcm(sentence)
                if pcm_16k and self._play_proc and self._play_proc.stdin:
                    self._play_proc.stdin.write(pcm_16k)
                    await self._play_proc.stdin.drain()
            except Exception as e:
                log.error(f"TTS playback error: {e}")

        self._speaking = False

    async def _tts_to_pcm(self, text: str) -> Optional[bytes]:
        """Convert text to 16kHz PCM using OpenAI TTS with streaming."""
        loop = asyncio.get_event_loop()

        def _generate():
            chunks = []
            with self._oai.audio.speech.with_streaming_response.create(
                model=TTS_MODEL,
                voice=self.tts_voice,
                input=text,
                response_format="pcm",  # Raw 24kHz s16le PCM
            ) as response:
                for chunk in response.iter_bytes(4096):
                    chunks.append(chunk)
            raw_24k = b"".join(chunks)
            return resample_24k_to_16k_simple(raw_24k)

        try:
            return await loop.run_in_executor(None, _generate)
        except Exception as e:
            log.error(f"TTS error: {e}")
            return None


# === CLI ===


def find_sco_nodes():
    """Find SCO sink/source node names from pw-dump."""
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
    """Check for incoming ringing call."""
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
    call = await asyncio.get_event_loop().run_in_executor(
        None, lambda: rc.call(to=args.number, timeout=args.timeout)
    )
    print(f"Call connected: {call}")

    bridge = ClaudeVoiceBridge(
        sco_sink=call.sco_nodes.sink,
        sco_source=call.sco_nodes.source,
        system_prompt=system_prompt,
        openai_api_key=api_key,
        tts_voice=args.voice,
    )

    stop_event = asyncio.Event()

    def on_signal():
        stop_event.set()

    def on_done():
        stop_event.set()

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, on_signal)
    bridge.on_conversation_done = on_done

    try:
        await bridge.start()
        print("Claude voice call started. Press Ctrl+C to stop.\n")

        run_task = asyncio.create_task(bridge.run())

        if args.max_duration:
            done, _ = await asyncio.wait(
                [run_task, asyncio.create_task(stop_event.wait())],
                timeout=args.max_duration,
                return_when=asyncio.FIRST_COMPLETED,
            )
        else:
            await asyncio.wait(
                [run_task, asyncio.create_task(stop_event.wait())],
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

    def on_signal():
        nonlocal stop
        stop = True

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, on_signal)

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
                sco_sink=sink, sco_source=source,
                system_prompt=system_prompt,
                openai_api_key=api_key, tts_voice=args.voice,
            )
            stop_event = asyncio.Event()
            bridge.on_conversation_done = lambda: stop_event.set()

            try:
                await bridge.start()
                run_task = asyncio.create_task(bridge.run())
                if args.max_duration:
                    await asyncio.wait(
                        [run_task, asyncio.create_task(stop_event.wait())],
                        timeout=args.max_duration,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                else:
                    await asyncio.wait(
                        [run_task, asyncio.create_task(stop_event.wait())],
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

    parser = argparse.ArgumentParser(description="Voice call with Claude (Whisper STT + Claude CLI + OpenAI TTS)")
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
