#!/usr/bin/env python3
"""MCP server exposing the robocall system as tools.

Run:
    uv run python mcp_server.py
"""

import logging
import os
import sys
from pathlib import Path

from mcp.server.fastmcp import FastMCP

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent))

from robocall import Call, Robocall

log = logging.getLogger("robocall.mcp")

mcp = FastMCP(
    "robocall",
    instructions="Robocall system: make/receive phone calls with AI voice agent via Android + Bluetooth HFP",
)

# Shared state
_robocall = Robocall()
_active_calls: dict[str, Call] = {}
_listener_task = None


def _load_api_key() -> str:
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
                return v.strip().strip("\"'")
    return ""


# === Status Tools ===


@mcp.tool()
def check_status() -> dict:
    """Check ADB, Bluetooth, and cellular signal status."""
    return {
        "adb": _robocall.check_adb(),
        "bluetooth": _robocall.check_bluetooth(),
        "signal": _robocall.check_signal(),
    }


@mcp.tool()
def list_calls() -> list[dict]:
    """List all active and completed calls."""
    return [
        {
            "sid": c.sid[:8],
            "number": c.number,
            "status": c.status.value,
            "direction": c.direction,
            "duration": c.duration,
        }
        for c in _active_calls.values()
    ]


# === Call Tools ===


@mcp.tool()
def make_call(number: str, timeout: int = 90) -> dict:
    """Dial a phone number. Returns call info once connected.

    Args:
        number: Phone number in E.164 format (e.g. +966XXXXXXXXX)
        timeout: Seconds to wait for the call to be answered
    """
    call = _robocall.call(to=number, timeout=timeout)
    _active_calls[call.sid] = call
    return {
        "sid": call.sid[:8],
        "status": call.status.value,
        "sco_sink": call.sco_nodes.sink if call.sco_nodes else None,
        "sco_source": call.sco_nodes.source if call.sco_nodes else None,
    }


@mcp.tool()
def hangup(call_sid: str = "") -> dict:
    """Hang up a call. If no call_sid, hangs up all calls.

    Args:
        call_sid: First 8 chars of call SID (from make_call/list_calls). Empty = hang up all.
    """
    if call_sid:
        for sid, call in _active_calls.items():
            if sid.startswith(call_sid):
                call.hangup()
                return {"status": "hung_up", "sid": sid[:8]}
        return {"error": f"Call {call_sid} not found"}
    else:
        _robocall.hangup_all()
        return {"status": "all_hung_up"}


@mcp.tool()
def send_dtmf(digits: str, delay_ms: int = 200) -> dict:
    """Send DTMF tones (phone keypad) during an active call.

    Args:
        digits: DTMF digits to send (0-9, *, #). E.g. "1234#"
        delay_ms: Delay between digits in milliseconds
    """
    Call.send_dtmf(digits, delay_ms)
    return {"status": "sent", "digits": digits}


@mcp.tool()
def play_audio(audio_file: str, call_sid: str = "") -> dict:
    """Play a WAV audio file into an active call.

    Args:
        audio_file: Path to WAV file to play
        call_sid: Call SID (first 8 chars). If empty, uses the most recent call.
    """
    call = _find_call(call_sid)
    if not call:
        return {"error": "No active call found"}
    call.play(audio_file)
    return {"status": "played", "file": audio_file}


@mcp.tool()
def record_call(duration: float = 10, output: str = "", call_sid: str = "") -> dict:
    """Record audio from an active call.

    Args:
        duration: Seconds to record
        output: Output file path. Auto-generated if empty.
        call_sid: Call SID (first 8 chars). If empty, uses the most recent call.
    """
    call = _find_call(call_sid)
    if not call:
        return {"error": "No active call found"}
    rec = call.record(duration=duration, output=output or None)
    return {
        "status": "recorded",
        "path": rec.path,
        "duration": rec.duration,
        "has_audio": rec.has_audio,
    }


# === AI Voice Agent Tools ===


@mcp.tool()
def start_ai_call(
    number: str,
    task_instructions: str = "",
    voice: str = "alloy",
    max_duration: float = 300,
) -> dict:
    """Make a phone call with an AI voice agent (OpenAI Realtime API).

    The AI will have a real-time voice conversation with the callee.
    The task_instructions are injected into a template that already includes
    general phone behavior rules, tool usage guidance, and language detection.

    Args:
        number: Phone number to call (E.164 format)
        task_instructions: Task-specific instructions for the AI (e.g. "You are calling to schedule
            a dentist appointment. Ask for available times next week. The patient name is Faris Hijazi.")
            These are placed inside a template with general call-handling rules.
        voice: Voice to use (alloy, ash, ballad, coral, echo, sage, shimmer, verse)
        max_duration: Max call duration in seconds
    """
    import subprocess

    from realtime_bridge import build_instructions

    full_instructions = build_instructions(task_instructions)
    cmd = [
        "uv",
        "run",
        "--project",
        "/home/faris/robocall",
        "python",
        "/home/faris/robocall/ai_call.py",
        number,
        "--voice",
        voice,
        "--max-duration",
        str(max_duration),
        "-i",
        full_instructions,
    ]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return {"status": "started", "pid": proc.pid, "number": number}


@mcp.tool()
def start_listener(
    max_duration: float = 300,
    task_instructions: str = "",
    voice: str = "alloy",
) -> dict:
    """Start listening for incoming calls. The AI will auto-answer and talk.

    The task_instructions are injected into a template with general call-handling rules.

    Args:
        max_duration: Max duration per call in seconds
        task_instructions: Task-specific instructions for the AI when answering calls
        voice: Voice to use
    """
    import subprocess

    from realtime_bridge import build_instructions

    full_instructions = build_instructions(task_instructions)
    cmd = [
        "uv",
        "run",
        "--project",
        "/home/faris/robocall",
        "python",
        "/home/faris/robocall/ai_call.py",
        "--listen",
        "--voice",
        voice,
        "--max-duration",
        str(max_duration),
        "-i",
        full_instructions,
    ]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return {"status": "listening", "pid": proc.pid}


@mcp.tool()
def start_claude_call(
    number: str,
    task_instructions: str = "",
    voice: str = "alloy",
    max_duration: float = 300,
) -> dict:
    """Make a phone call with Claude as the AI brain (Whisper STT + Claude CLI + OpenAI TTS).

    Unlike start_ai_call (which uses OpenAI Realtime API), this uses Claude Code as the LLM.
    Higher latency (~2-4s per turn) but uses Claude's intelligence and has no per-minute audio cost.

    Args:
        number: Phone number to call (E.164 format)
        task_instructions: Task-specific instructions (injected into a template with general rules)
        voice: TTS voice (alloy, ash, ballad, coral, echo, sage, shimmer, verse)
        max_duration: Max call duration in seconds
    """
    import subprocess

    from claude_call import build_system_prompt

    full_prompt = build_system_prompt(task_instructions)
    cmd = [
        "uv",
        "run",
        "--project",
        "/home/faris/robocall",
        "python",
        "/home/faris/robocall/claude_call.py",
        number,
        "--voice",
        voice,
        "--max-duration",
        str(max_duration),
        "-i",
        full_prompt,
    ]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return {"status": "started", "pid": proc.pid, "number": number, "mode": "claude"}


@mcp.tool()
def start_claude_listener(
    max_duration: float = 300,
    task_instructions: str = "",
    voice: str = "alloy",
) -> dict:
    """Listen for incoming calls with Claude as the AI brain.

    Args:
        max_duration: Max duration per call in seconds
        task_instructions: Task-specific instructions
        voice: TTS voice
    """
    import subprocess

    from claude_call import build_system_prompt

    full_prompt = build_system_prompt(task_instructions)
    cmd = [
        "uv",
        "run",
        "--project",
        "/home/faris/robocall",
        "python",
        "/home/faris/robocall/claude_call.py",
        "--listen",
        "--voice",
        voice,
        "--max-duration",
        str(max_duration),
        "-i",
        full_prompt,
    ]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return {"status": "listening", "pid": proc.pid, "mode": "claude"}


@mcp.tool()
def stop_listener() -> dict:
    """Stop any incoming call listener (both OpenAI Realtime and Claude modes)."""
    import subprocess

    r1 = subprocess.run(["pkill", "-f", "ai_call.py --listen"], capture_output=True, text=True)
    r2 = subprocess.run(["pkill", "-f", "claude_call.py --listen"], capture_output=True, text=True)
    stopped = r1.returncode == 0 or r2.returncode == 0
    return {"status": "stopped" if stopped else "not_running"}


# === Helpers ===


def _find_call(call_sid: str = "") -> Call | None:
    """Find a call by SID prefix, or return the most recent active call."""
    if call_sid:
        for sid, call in _active_calls.items():
            if sid.startswith(call_sid):
                return call
        return None
    # Return most recent in-progress call
    for call in reversed(list(_active_calls.values())):
        if call.status.value == "in-progress":
            return call
    return None


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    mcp.run()
