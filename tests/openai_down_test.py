"""OpenAI failing under a call, on the real bridge: a fake local OpenAI, and shell stand-ins for pw-play/pw-record."""

import asyncio
import json
import time
from types import SimpleNamespace

import pytest
import websockets

import ai_call
import openai_down
import realtime_bridge
from realtime_bridge import BridgeConfig, RealtimeBridge

CLIP = openai_down.message()[32000:64000]  # one second of the real message
FAILURES = ["refused", "hang", "bad_key", "no_quota", "drop"]


@pytest.fixture
def hold(monkeypatch, tmp_path):
    """Hold one simulated call; returns (message played, alerts, hangups, seconds)."""
    alerts, hangups = [], []
    for name, body in (
        ("pw-record", "while head -c 3200 /dev/zero; do sleep 0.1; done"),
        ("pw-play", f"exec cat > {tmp_path}/played"),
    ):
        (tmp_path / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=":")
    monkeypatch.setattr(realtime_bridge, "LOGS_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(openai_down, "CONNECT_S", 1.0)
    monkeypatch.setattr(openai_down, "message", lambda heard="": CLIP)
    monkeypatch.setattr(openai_down, "alert", lambda who, why: alerts.append(who))
    monkeypatch.setattr(ai_call, "_adb", lambda *a, **k: hangups.append("in"))
    call = SimpleNamespace(hangup=lambda: hangups.append("out"), duration=1.0)

    def run(mode, direction, on_call=True, seconds=3):
        async def openai(ws):
            await ws.send(json.dumps({"type": "session.created"}))
            if mode == "no_quota":
                await ws.send(json.dumps({"type": "error", "error": {"code": "insufficient_quota"}}))
            if mode == "end_call":
                await ws.send(json.dumps({"type": "response.function_call_arguments.done", "name": "end_call"}))
            t = time.monotonic()
            async for _ in ws:  # the caller's audio
                if mode == "drop" and time.monotonic() - t > 0.5:
                    return

        async def hang(reader, writer):
            await asyncio.sleep(10)

        async def go():
            if mode == "hang":
                server = await asyncio.start_server(hang, "127.0.0.1", 0)
            else:
                refuse = (lambda ws, request: ws.respond(401, "bad key")) if mode == "bad_key" else None
                server = await websockets.serve(openai, "127.0.0.1", 0, process_request=refuse)
            port = 9 if mode == "refused" else list(server.sockets)[0].getsockname()[1]
            monkeypatch.setattr(realtime_bridge, "API_URL", f"ws://127.0.0.1:{port}")
            monkeypatch.setattr(ai_call, "find_sco_nodes", lambda: ("sink", "source") if on_call else (None, None))
            bridge = RealtimeBridge("sink", "source", BridgeConfig(api_key="k"), direction)
            t = time.monotonic()
            await bridge.preconnect()
            if direction == "incoming":
                await ai_call._run_bridge_standalone(bridge, seconds, "+966500000000")
            else:
                await ai_call._run_bridge(bridge, call, seconds, "+966500000000")
            assert bridge._play_proc is None  # nothing left running
            server.close()
            return time.monotonic() - t

        took = asyncio.run(go())
        return CLIP in (tmp_path / "played").read_bytes(), alerts, hangups, took

    return run


@pytest.mark.parametrize("direction", ["incoming", "outgoing"])
@pytest.mark.parametrize("mode", FAILURES)
def test_openai_failing_plays_the_message_alerts_and_hangs_up(hold, mode, direction):
    played, alerts, hangups, took = hold(mode, direction, seconds=20)
    assert played and alerts == ["+966500000000"] and len(hangups) == 1
    assert took < 5


@pytest.mark.parametrize("direction", ["incoming", "outgoing"])
@pytest.mark.parametrize("mode", ["ok", "end_call"])
def test_a_normal_call_is_left_alone(hold, mode, direction):
    played, alerts, hangups, took = hold(mode, direction)
    assert not played and not alerts and len(hangups) == 1
    assert took > 2


def test_nothing_is_said_or_sent_when_the_caller_already_hung_up(hold):
    played, alerts, hangups, _ = hold("drop", "incoming", on_call=False)
    assert not played and not alerts and len(hangups) == 1


def test_the_message_is_english_only_on_an_english_call():
    ar, en = openai_down.message(), openai_down.message("Hello, who is this?")
    assert ar != en and openai_down.message("Hello? ألو") == ar
