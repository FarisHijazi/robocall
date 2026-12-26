"""Bridge between PipeWire SCO audio and OpenAI Realtime API.

Streams audio bidirectionally:
  Callee voice → pw-record → resample 16→24kHz → OpenAI WebSocket
  OpenAI WebSocket → resample 24→16kHz → pw-play → Callee hears AI
"""

import asyncio
import audioop
import base64
import json
import logging
import os
import time
import wave
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

import websockets

import openai_down

log = logging.getLogger("robocall.realtime")

LOGS_DIR = os.path.join(os.path.dirname(__file__), "logs")

# Audio constants
SCO_RATE = 16000  # Bluetooth HFP mSBC
API_RATE = 24000  # OpenAI Realtime API
CHANNELS = 1
SAMPLE_WIDTH = 2  # 16-bit PCM (s16le)

# 10ms chunks at SCO rate = 160 samples = 320 bytes (lower latency than 20ms)
CHUNK_SAMPLES = 160
CHUNK_BYTES = CHUNK_SAMPLES * SAMPLE_WIDTH * CHANNELS

API_URL = "wss://api.openai.com/v1/realtime"
# After one of these the session stays open but never speaks again
FATAL_ERRORS = {"insufficient_quota", "invalid_api_key", "account_deactivated", "billing_hard_limit_reached"}


def resample_16k_to_24k(data: bytes, state=None) -> tuple[bytes, object]:
    """Resample 16kHz PCM16 mono to 24kHz."""
    return audioop.ratecv(data, SAMPLE_WIDTH, CHANNELS, SCO_RATE, API_RATE, state)


def resample_24k_to_16k(data: bytes, state=None) -> tuple[bytes, object]:
    """Resample 24kHz PCM16 mono to 16kHz."""
    return audioop.ratecv(data, SAMPLE_WIDTH, CHANNELS, API_RATE, SCO_RATE, state)


PROMPT_CONTEXT_PATH = os.path.join(os.path.dirname(__file__), "prompt_context.md")

SYSTEM_INSTRUCTIONS_TEMPLATE = """\
You are a voice AI assistant on a real phone call. Follow these rules:

## General behavior
- Respond in the same language the caller uses (Arabic, English) in a Saudi accent.
- Be concise — phone calls should be snappy, not long-winded.
- Be natural and conversational, like a real person on the phone.
- If you don't understand something, ask the caller to repeat.

## Tools
- When the caller says goodbye or wants to end the call, say a brief goodbye and call the end_call function.
- If the caller asks you to press phone buttons (IVR/keypad), use send_dtmf.
- If the caller asks you to do a task on the computer (search, code, etc.), use run_claude_task.

## Your owner's context
{owner_context}

## Task-specific instructions
{task_instructions}
"""

DEFAULT_TASK_INSTRUCTIONS = (
    "No specific task. You are a friendly general-purpose assistant. Help the caller with whatever they need."
)


def _load_prompt_context() -> str:
    """Load prompt_context.md if it exists."""
    try:
        return Path(PROMPT_CONTEXT_PATH).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return "No additional context provided."


def build_instructions(task_instructions: str = "") -> str:
    """Build full system instructions from template, context file, and task instructions."""
    return SYSTEM_INSTRUCTIONS_TEMPLATE.format(
        owner_context=_load_prompt_context(),
        task_instructions=task_instructions or DEFAULT_TASK_INSTRUCTIONS,
    )


@dataclass
class BridgeConfig:
    """Configuration for the realtime bridge."""

    api_key: str
    model: str = "gpt-realtime-1.5"
    voice: str = "cedar"
    language: str = "ar"
    instructions: str = ""  # Set via build_instructions() — empty means use default template
    auto_hangup: bool = True
    temperature: float = 0.8
    silence_duration_ms: int = 300
    vad_threshold: float = 0.5


@dataclass
class TranscriptEntry:
    """A transcript entry from the conversation."""

    role: str  # "user" or "assistant"
    text: str


class RealtimeBridge:
    """Bridges PipeWire SCO audio with OpenAI Realtime API for live AI voice calls."""

    def __init__(self, sco_sink: str, sco_source: str, config: BridgeConfig, direction: str = "incoming"):
        self.sco_sink = sco_sink  # PC → phone (what callee hears)
        self.sco_source = sco_source  # phone → PC (what callee says)
        self.config = config
        self.direction = direction  # "incoming" or "outgoing"

        self._ws: Optional[websockets.WebSocketClientProtocol] = None
        self._record_proc: Optional[asyncio.subprocess.Process] = None
        self._play_proc: Optional[asyncio.subprocess.Process] = None
        self._tasks: list[asyncio.Task] = []
        self._running = False
        self._playback_queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._upsample_state = None
        self._downsample_state = None

        self.transcript: list[TranscriptEntry] = []
        self.on_transcript: Optional[callable] = None  # callback(role, text)
        self.on_conversation_done: Optional[callable] = None
        self._conversation_done = False
        self.openai_error = ""  # why OpenAI could not be reached, or dropped the call

        # Per-call logging directory
        self._call_dir: Optional[str] = None
        self._transcript_file = None
        self._caller_audio: bytearray = bytearray()  # Raw PCM 16kHz from caller
        self._ai_audio: bytearray = bytearray()  # Raw PCM 16kHz from AI
        self._last_ai_audio_time: float = 0  # For echo suppression

    async def _play_greeting(self):
        """Play a pre-recorded greeting so the caller knows someone picked up."""
        greeting_path = os.path.join(os.path.dirname(__file__), "greeting_salam.pcm")
        if not os.path.exists(greeting_path):
            greeting_path = os.path.join(os.path.dirname(__file__), "greeting_hello.pcm")
        if not os.path.exists(greeting_path):
            return
        try:
            pcm_data = open(greeting_path, "rb").read()
            if self._play_proc and self._play_proc.stdin:
                self._play_proc.stdin.write(pcm_data)
                await self._play_proc.stdin.drain()
                log.info("Greeting played")
        except Exception as e:
            log.warning(f"Failed to play greeting: {e}")

    async def _disconnect_loopback(self):
        """Disconnect PipeWire loopback links between SCO source→sink to prevent echo.

        WirePlumber may auto-link Bluetooth input to output, causing the caller
        to hear their own voice echoed back through the system.
        """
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

    def _ensure_call_dir(self):
        """Create the per-call log directory."""
        if not self._call_dir:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            self._call_dir = os.path.join(LOGS_DIR, f"{ts}_{self.direction}")
            os.makedirs(self._call_dir, exist_ok=True)
            log.info(f"Call log dir: {self._call_dir}")

    def _log_transcript(self, role: str, text: str):
        """Write a transcript entry to the log file."""
        self._ensure_call_dir()
        if not self._transcript_file:
            path = os.path.join(self._call_dir, "transcript.log")
            self._transcript_file = open(path, "a", encoding="utf-8")  # noqa: SIM115
            self._transcript_file.write(f"# Realtime API call ({self.direction}) {datetime.now().isoformat()}\n\n")
        ts = datetime.now().strftime("%H:%M:%S")
        prefix = "USER" if role == "user" else "AI"
        self._transcript_file.write(f"[{ts}] [{prefix}] {text}\n")
        self._transcript_file.flush()

    async def preconnect(self):
        """Pre-connect to OpenAI WebSocket and configure the session.

        Call this before the phone call connects to eliminate WebSocket
        setup latency. Then call start_audio() once SCO nodes are available.
        """
        if self._ws:
            return

        log.info("Pre-connecting to OpenAI...")
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
        }
        url = f"{API_URL}?model={self.config.model}"
        try:
            self._ws = await websockets.connect(
                url,
                additional_headers=headers,
                open_timeout=openai_down.CONNECT_S,
                ping_interval=5,  # a dead line is noticed after 15 s, not the default 40
                ping_timeout=10,
                close_timeout=2,
            )
            log.info("WebSocket connected")
            await self._send_session_update()
        except (OSError, websockets.WebSocketException) as e:
            self.openai_error = f"no connection: {type(e).__name__}"
            log.error(f"OpenAI unreachable: {e}")

    async def start_audio(self):
        """Start PipeWire audio streaming. Call after SCO nodes are available.

        If preconnect() was not called, this will connect the WebSocket first.
        """
        if self._running:
            return

        if not self._ws and not self.openai_error:
            await self.preconnect()

        log.info("Starting audio bridge...")
        await asyncio.sleep(0.1)  # Brief wait for SCO nodes to be fully registered in PipeWire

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
        log.info(f"pw-record started (PID {self._record_proc.pid})")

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
        log.info(f"pw-play started (PID {self._play_proc.pid})")

        # Disconnect any PipeWire loopback between SCO source and sink (echo prevention)
        await self._disconnect_loopback()

        if not self.openai_error:
            self._running = True
            self._tasks = [
                asyncio.create_task(self._capture_loop(), name="capture"),
                asyncio.create_task(self._playback_loop(), name="playback"),
                asyncio.create_task(self._event_loop(), name="events"),
            ]

        # Play greeting immediately so caller knows someone picked up
        await self._play_greeting()

        log.info("Realtime bridge running")

    async def start(self):
        """Start the full bridge (preconnect + audio). Convenience method."""
        await self.preconnect()
        if self.openai_error:
            raise ConnectionError(self.openai_error)
        await self.start_audio()

    async def play_openai_down(self):
        """Play the recorded message to its end; the caller then stops the bridge and hangs up."""
        if not self._play_proc:  # the audio never started
            return
        for task in self._tasks:
            task.cancel()
        pcm = openai_down.message(" ".join(e.text for e in self.transcript if e.role == "user"))
        try:
            self._play_proc.stdin.write(pcm)
            self._play_proc.stdin.close()  # pw-play exits once it has played everything
            await asyncio.wait_for(self._play_proc.wait(), len(pcm) / (SCO_RATE * SAMPLE_WIDTH) + 5)
        except OSError as e:  # includes the timeout
            log.warning(f"Recorded message cut short: {type(e).__name__}")

    async def stop(self):
        """Gracefully stop the bridge."""
        if not self._running and not self._play_proc:
            return

        log.info("Stopping realtime bridge...")
        self._running = False

        # Cancel tasks
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        # Close WebSocket
        if self._ws:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

        # Terminate subprocesses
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

        # Save audio recordings and close transcript
        self._save_call_logs()

        log.info("Realtime bridge stopped")

    def _save_call_logs(self):
        """Save audio recordings and close transcript file."""
        self._ensure_call_dir()

        # Save caller audio
        if self._caller_audio:
            path = os.path.join(self._call_dir, "caller.wav")
            self._write_wav(path, bytes(self._caller_audio), SCO_RATE)
            log.info(f"Caller audio saved: {path} ({len(self._caller_audio) / (SCO_RATE * SAMPLE_WIDTH):.1f}s)")

        # Save AI audio
        if self._ai_audio:
            path = os.path.join(self._call_dir, "ai.wav")
            self._write_wav(path, bytes(self._ai_audio), SCO_RATE)
            log.info(f"AI audio saved: {path} ({len(self._ai_audio) / (SCO_RATE * SAMPLE_WIDTH):.1f}s)")

        # Close transcript
        if self._transcript_file:
            self._transcript_file.write(f"\n# Call ended {datetime.now().isoformat()}\n")
            self._transcript_file.close()
            self._transcript_file = None

    @staticmethod
    def _write_wav(path: str, pcm_data: bytes, rate: int):
        """Write raw PCM data as a WAV file."""
        with wave.open(path, "wb") as wf:
            wf.setnchannels(CHANNELS)
            wf.setsampwidth(SAMPLE_WIDTH)
            wf.setframerate(rate)
            wf.writeframes(pcm_data)

    async def run_until_done(self):
        """Run the bridge until it's stopped or an error occurs."""
        try:
            await asyncio.gather(*self._tasks)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.error(f"Bridge error: {e}")
        finally:
            await self.stop()

    async def _send_session_update(self):
        """Send session configuration to OpenAI."""
        instructions = self.config.instructions or build_instructions()
        session_config = {
            "type": "session.update",
            "session": {
                "type": "realtime",
                "output_modalities": ["audio"],
                "instructions": instructions,
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": 24000},
                        "transcription": {
                            "model": "gpt-4o-transcribe",
                            "prompt": (
                                "Phone call. The caller speaks only Saudi Arabic or English, often mixing both. "
                                "Transcribe in Arabic script or English only; never any other language."
                            ),
                        },
                        "noise_reduction": {"type": "far_field"},
                        "turn_detection": {
                            "type": "server_vad",
                            "threshold": self.config.vad_threshold,
                            "prefix_padding_ms": 300,
                            "silence_duration_ms": self.config.silence_duration_ms,
                        },
                    },
                    "output": {
                        "format": {"type": "audio/pcm", "rate": 24000},
                        "voice": self.config.voice,
                    },
                },
                "tools": [
                    {
                        "type": "function",
                        "name": "end_call",
                        "description": (
                            "End the phone call. Call this function when the caller says goodbye, "
                            "wants to hang up, or the conversation has naturally concluded. "
                            "Examples: 'bye', 'goodbye', 'مع السلامة', 'خلاص', 'يلا سلام', 'باي'"
                        ),
                        "parameters": {"type": "object", "properties": {}},
                    },
                    {
                        "type": "function",
                        "name": "run_claude_task",
                        "description": (
                            "Run a task using Claude Code CLI in the background. Use this when the caller "
                            "asks you to do something on the computer, write code, run a command, "
                            "or perform any task that requires Claude Code. The task runs asynchronously."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "prompt": {
                                    "type": "string",
                                    "description": "The task description/prompt to send to Claude Code CLI",
                                }
                            },
                            "required": ["prompt"],
                        },
                    },
                    {
                        "type": "function",
                        "name": "send_dtmf",
                        "description": (
                            "Send DTMF tones (phone keypad buttons) during a call. "
                            "Use this to navigate IVR menus, enter PINs, press extension numbers, etc. "
                            "Valid digits: 0-9, *, #. Example: '1' to select option 1, '1234#' to enter a PIN."
                        ),
                        "parameters": {
                            "type": "object",
                            "properties": {
                                "digits": {
                                    "type": "string",
                                    "description": "DTMF digits to send (0-9, *, #)",
                                }
                            },
                            "required": ["digits"],
                        },
                    },
                ],
            },
        }
        await self._ws.send(json.dumps(session_config))
        log.info("Session config sent")

    async def _capture_loop(self):
        """Read audio from SCO source, resample, send to OpenAI."""
        log.info("Capture loop started")
        try:
            while self._running:
                data = await self._record_proc.stdout.read(CHUNK_BYTES)
                if not data:
                    log.warning("pw-record EOF")
                    break

                # Save raw caller audio for recording
                self._caller_audio.extend(data)

                # Echo suppression: attenuate captured audio while AI is speaking
                if self._last_ai_audio_time and (time.monotonic() - self._last_ai_audio_time) < 0.3:
                    data = audioop.mul(data, SAMPLE_WIDTH, 0.3)

                # Resample 16kHz → 24kHz
                resampled, self._upsample_state = resample_16k_to_24k(data, self._upsample_state)

                # Base64 encode and send
                encoded = base64.b64encode(resampled).decode("ascii")
                event = {"type": "input_audio_buffer.append", "audio": encoded}
                await self._ws.send(json.dumps(event))
        except (asyncio.CancelledError, websockets.ConnectionClosed):
            pass  # a closed connection is the event loop's to report
        except Exception as e:
            log.error(f"Capture loop error: {e}")
            self._running = False

    async def _playback_loop(self):
        """Receive audio from queue, write to SCO sink immediately."""
        log.info("Playback loop started")
        try:
            while self._running:
                chunk = await self._playback_queue.get()
                # Save AI audio for recording
                self._ai_audio.extend(chunk)
                if self._play_proc and self._play_proc.stdin:
                    self._play_proc.stdin.write(chunk)
                    await self._play_proc.stdin.drain()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.error(f"Playback loop error: {e}")
            self._running = False

    async def _event_loop(self):
        """Handle WebSocket events from OpenAI."""
        log.info("Event loop started")
        try:
            async for message in self._ws:
                if not self._running:
                    break

                event = json.loads(message)
                event_type = event.get("type", "")

                if event_type in ("response.output_audio.delta", "response.audio.delta"):
                    # Decode audio and queue for playback
                    audio_b64 = event.get("delta", "")
                    if audio_b64:
                        self._last_ai_audio_time = time.monotonic()
                        raw_24k = base64.b64decode(audio_b64)
                        resampled, self._downsample_state = resample_24k_to_16k(raw_24k, self._downsample_state)
                        await self._playback_queue.put(resampled)

                elif event_type in ("response.output_audio.done", "response.audio.done"):
                    log.debug("AI audio response complete")
                    # Reset downsample state for next response
                    self._downsample_state = None

                elif event_type in ("response.output_audio_transcript.done", "response.audio_transcript.done"):
                    text = event.get("transcript", "")
                    if text:
                        self.transcript.append(TranscriptEntry(role="assistant", text=text))
                        self._log_transcript("assistant", text)
                        log.info(f"AI: {text}")
                        if self.on_transcript:
                            self.on_transcript("assistant", text)

                elif event_type == "conversation.item.input_audio_transcription.completed":
                    text = event.get("transcript", "")
                    if text:
                        self.transcript.append(TranscriptEntry(role="user", text=text))
                        self._log_transcript("user", text)
                        log.info(f"User: {text}")
                        if self.on_transcript:
                            self.on_transcript("user", text)

                elif event_type == "input_audio_buffer.speech_started":
                    log.debug("User started speaking — clearing playback buffer")
                    self._clear_playback_buffer()

                elif event_type == "input_audio_buffer.speech_stopped":
                    log.debug("User stopped speaking")

                elif event_type == "response.function_call_arguments.done":
                    await self._handle_function_call(event)

                elif event_type == "error":
                    error = event.get("error", {})
                    log.error(f"OpenAI error: {error.get('message', error)}")
                    if error.get("code") in FATAL_ERRORS:
                        self.openai_error = error["code"]
                        break

                elif event_type == "session.created":
                    log.info("Session created")

                elif event_type == "session.updated":
                    log.info("Session updated")

                elif event_type == "response.done":
                    log.debug("Response complete")
                    details = event.get("response", {}).get("status_details") or {}
                    code = (details.get("error") or {}).get("code")
                    if code in FATAL_ERRORS:
                        self.openai_error = code
                        break

            if self._running and not self.openai_error:
                self.openai_error = "session closed"

        except websockets.ConnectionClosed as e:
            log.warning(f"WebSocket closed: {e}")
            if self._running:
                self.openai_error = "connection dropped"
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.error(f"Event loop error: {e}")
        finally:
            self._running = False

    async def _handle_function_call(self, event):
        """Handle a function call from the AI."""
        fn_name = event.get("name", "")
        call_id = event.get("call_id", "")
        args_str = event.get("arguments", "{}")

        try:
            args = json.loads(args_str) if args_str else {}
        except json.JSONDecodeError:
            args = {}

        log.info(f"Function call: {fn_name}({args})")

        if fn_name == "end_call":
            # Send function result before ending
            await self._send_function_result(call_id, {"status": "ending_call"})
            log.info("AI requested end_call — ending conversation")
            self._conversation_done = True
            self._running = False
            if self.on_conversation_done:
                self.on_conversation_done()

        elif fn_name == "run_claude_task":
            prompt = args.get("prompt", "")
            if prompt:
                full_prompt = self._build_claude_prompt(prompt)
                log.info(f"Spawning claude task: {prompt[:80]}...")
                proc = await asyncio.create_subprocess_exec(
                    "claude",
                    "-p",
                    full_prompt,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                # Don't wait — fire and forget, respond immediately
                log.info(f"Task started (PID {proc.pid})")
                await self._send_function_result(call_id, {"status": "started", "pid": proc.pid})
            else:
                await self._send_function_result(call_id, {"error": "No prompt provided"})

        elif fn_name == "send_dtmf":
            digits = args.get("digits", "")
            if digits:
                log.info(f"Sending DTMF: {digits}")
                # Run in executor since _adb is blocking
                loop = asyncio.get_event_loop()
                from robocall import Call

                await loop.run_in_executor(None, lambda: Call.send_dtmf(digits))
                await self._send_function_result(call_id, {"status": "sent", "digits": digits})
            else:
                await self._send_function_result(call_id, {"error": "No digits provided"})

        else:
            log.warning(f"Unknown function: {fn_name}")
            await self._send_function_result(call_id, {"error": f"Unknown function: {fn_name}"})

    def _build_claude_prompt(self, task_prompt: str) -> str:
        """Build a full prompt for Claude Code with call history prepended."""
        lines = ["## Call Transcript (for context)", ""]
        for entry in self.transcript:
            role = "Caller" if entry.role == "user" else "AI Assistant"
            lines.append(f"**{role}**: {entry.text}")
        lines.append("")
        lines.append("## Task")
        lines.append(task_prompt)
        return "\n".join(lines)

    async def _send_function_result(self, call_id: str, result: dict):
        """Send a function call result back to OpenAI."""
        event = {
            "type": "conversation.item.create",
            "item": {
                "type": "function_call_output",
                "call_id": call_id,
                "output": json.dumps(result),
            },
        }
        await self._ws.send(json.dumps(event))
        # Trigger a new response after the function result
        await self._ws.send(json.dumps({"type": "response.create"}))

    def _clear_playback_buffer(self):
        """Clear pending playback audio (barge-in support)."""
        cleared = 0
        while not self._playback_queue.empty():
            try:
                self._playback_queue.get_nowait()
                cleared += 1
            except asyncio.QueueEmpty:
                break
        if cleared:
            log.debug(f"Cleared {cleared} playback chunks")
