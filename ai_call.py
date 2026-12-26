#!/usr/bin/env python3
"""Make or receive phone calls with a real-time AI voice agent.

Usage:
    # Outgoing call
    python ai_call.py +966XXXXXXXXX

    # Listen for incoming calls and auto-answer
    python ai_call.py --listen
"""

import argparse
import asyncio
import logging
import os
import re
import signal
import sys
import time
from pathlib import Path

import openai_down
from realtime_bridge import BridgeConfig, RealtimeBridge
from robocall import Robocall, _adb, _run

log = logging.getLogger("robocall")

PHONE_MAC = "64:A2:F9:B8:21:94"


def load_api_key() -> str:
    """Load OPENAI_API_KEY from environment or ~/.env file."""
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

    print("ERROR: OPENAI_API_KEY not found in environment or ~/.env")
    sys.exit(1)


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
    """Check if there's an incoming ringing call. Returns caller number or None."""
    try:
        dump = _adb("shell", "dumpsys telecom", timeout=5)
    except Exception:
        return None

    # Look for a ringing call
    if "Ringing calls:" not in dump:
        return None

    # Extract the ringing calls section
    ringing_section = dump.split("Ringing calls:")[1].split("\n")
    for line in ringing_section[:5]:
        # Look for a call ID like TC@XX
        match = re.search(r"TC@(\d+)", line)
        if match:
            # Try to find the caller number from the call entry
            tc_id = match.group(0)
            call_pattern = rf"Call {tc_id}:\s*\{{(.*?)\}}"
            call_match = re.search(call_pattern, dump, re.DOTALL)
            if call_match:
                block = call_match.group(1)
                # Extract phone number
                num_match = re.search(r"tel:(\+?\d+)", block)
                caller = num_match.group(1) if num_match else "unknown"
                return caller

    return None


def answer_call():
    """Answer an incoming call via ADB."""
    try:
        # KEYCODE_HEADSETHOOK is the most reliable way to answer
        _adb("shell", "input keyevent 79")
        log.info("Call answered via HEADSETHOOK")
        return True
    except Exception:
        try:
            # Fallback: swipe up on lock screen answer button
            _adb("shell", "input keyevent KEYCODE_CALL")
            return True
        except Exception as e:
            log.error(f"Failed to answer call: {e}")
            return False


def wait_for_sco_nodes(timeout=15):
    """Wait for SCO nodes to appear after call connects."""
    for i in range(timeout):
        sink, source = find_sco_nodes()
        if sink and source:
            return sink, source
        time.sleep(1)
    return None, None


async def run_ai_call(args):
    """Execute an outgoing AI-powered phone call."""
    api_key = load_api_key()
    rc = Robocall()

    print(f"ADB: {'OK' if rc.check_adb() else 'NOT CONNECTED'}")
    print(f"Bluetooth: {'OK' if rc.check_bluetooth() else 'NOT CONNECTED'}")
    print(f"Signal: {'OK' if rc.check_signal() else 'NO SIGNAL'}")

    if not rc.check_adb():
        print("ERROR: ADB not connected")
        return
    if not rc.check_bluetooth():
        print("ERROR: Bluetooth not connected")
        return

    config_kwargs = dict(api_key=api_key, model=args.model, voice=args.voice, language=args.language)
    if args.instructions:
        config_kwargs["instructions"] = args.instructions
    config = BridgeConfig(**config_kwargs)

    # Pre-connect to OpenAI while we wait for the call to connect
    bridge = RealtimeBridge(sco_sink="", sco_source="", config=config, direction="outgoing")
    preconnect_task = asyncio.create_task(bridge.preconnect())

    # Make the call in a thread so preconnect runs concurrently
    print(f"\nCalling {args.number}...")
    loop = asyncio.get_event_loop()
    call = await loop.run_in_executor(None, lambda: rc.call(to=args.number, timeout=args.timeout))
    print(f"Call connected: {call}")

    # Ensure preconnect is done
    await preconnect_task

    # Now set the SCO nodes and start audio
    bridge.sco_sink = call.sco_nodes.sink
    bridge.sco_source = call.sco_nodes.source

    await _run_bridge(bridge, call, args.max_duration, args.number)


async def run_listen_mode(args):
    """Listen for incoming calls and auto-answer with AI."""
    api_key = load_api_key()
    rc = Robocall()

    print(f"ADB: {'OK' if rc.check_adb() else 'NOT CONNECTED'}")
    print(f"Bluetooth: {'OK' if rc.check_bluetooth() else 'NOT CONNECTED'}")

    if not rc.check_adb():
        print("ERROR: ADB not connected")
        return
    if not rc.check_bluetooth():
        print("ERROR: Bluetooth not connected")
        return

    print("\nListening for incoming calls... (Ctrl+C to stop)\n")

    stop = False

    def on_signal():
        nonlocal stop
        stop = True

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, on_signal)

    while not stop:
        caller = detect_incoming_call()
        if caller:
            log.info(f"Incoming call from {caller}!")
            print(f"\n=== INCOMING CALL from {caller} ===")

            # Pre-connect to OpenAI while answering
            config_kwargs = dict(api_key=api_key, model=args.model, voice=args.voice, language=args.language)
            if args.instructions:
                config_kwargs["instructions"] = args.instructions
            config = BridgeConfig(**config_kwargs)
            bridge = RealtimeBridge(sco_sink="", sco_source="", config=config, direction="incoming")
            preconnect_task = asyncio.create_task(bridge.preconnect())

            # Answer the call
            if not answer_call():
                log.error("Failed to answer")
                await asyncio.sleep(5)
                continue

            # Wait for SCO nodes
            log.info("Waiting for SCO audio nodes...")
            sink, source = wait_for_sco_nodes(timeout=15)
            if not sink or not source:
                log.error("SCO nodes did not appear")
                _adb("shell", "input keyevent KEYCODE_ENDCALL")
                await asyncio.sleep(2)
                continue

            # Ensure preconnect done
            await preconnect_task
            bridge.sco_sink = sink
            bridge.sco_source = source

            log.info(f"SCO nodes: sink={sink}, source={source}")
            await _run_bridge_standalone(bridge, args.max_duration, caller)

            print(f"\nCall from {caller} ended.\n")
            print("Listening for incoming calls...\n")

        await asyncio.sleep(2)


async def _say_openai_down(bridge, who):
    """OpenAI failed while the other person is still on the line: recorded message, then an alert to Faris."""
    if not bridge.openai_error or not all(find_sco_nodes()):
        return
    openai_down.alert(who, bridge.openai_error)
    await bridge.play_openai_down()


async def _run_bridge(bridge, call, max_duration, number):
    """Run the bridge for an outgoing call with auto-hangup support."""
    stop_event = asyncio.Event()

    def on_signal():
        print("\nStopping...")
        stop_event.set()

    def on_done():
        log.info("Conversation ended, hanging up...")
        stop_event.set()

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, on_signal)

    bridge.on_conversation_done = on_done

    try:
        await bridge.start_audio()
        print("AI conversation started. Press Ctrl+C to stop.\n")

        async def _watch_bridge():
            while bridge._running:
                await asyncio.sleep(0.5)
            stop_event.set()

        watch_task = asyncio.create_task(_watch_bridge())

        if max_duration:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=max_duration)
            except asyncio.TimeoutError:
                print(f"\nMax duration ({max_duration}s) reached")
        else:
            await stop_event.wait()

        watch_task.cancel()

    except Exception as e:
        log.error(f"Error: {e}")
    finally:
        if bridge._conversation_done:
            await asyncio.sleep(2)
        await _say_openai_down(bridge, number)
        await bridge.stop()
        call.hangup()
        _print_summary(bridge, call.duration)


async def _run_bridge_standalone(bridge, max_duration, caller):
    """Run the bridge for an incoming call (no Call object)."""
    stop_event = asyncio.Event()

    def on_signal():
        stop_event.set()

    def on_done():
        log.info("Conversation ended, hanging up...")
        stop_event.set()

    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, on_signal)

    bridge.on_conversation_done = on_done

    try:
        await bridge.start_audio()
        log.info("AI conversation started on incoming call")

        # Monitor bridge — if it stops (caller hung up, error, etc.), set stop_event
        async def _watch_bridge():
            while bridge._running:
                await asyncio.sleep(0.5)
            stop_event.set()

        watch_task = asyncio.create_task(_watch_bridge())

        if max_duration:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=max_duration)
            except asyncio.TimeoutError:
                log.info(f"Max duration ({max_duration}s) reached")
        else:
            await stop_event.wait()

        watch_task.cancel()

    except Exception as e:
        log.error(f"Error: {e}")
    finally:
        if bridge._conversation_done:
            await asyncio.sleep(2)
        await _say_openai_down(bridge, caller)
        await bridge.stop()
        try:
            _adb("shell", "input keyevent KEYCODE_ENDCALL")
        except Exception:
            pass
        _print_summary(bridge, None)


def _print_summary(bridge, duration):
    """Print call summary with transcript."""
    if duration:
        print(f"\nCall ended. Duration: {duration:.1f}s")
    else:
        print("\nCall ended.")

    if bridge.transcript:
        print("\n=== Transcript ===")
        for entry in bridge.transcript:
            prefix = "USER" if entry.role == "user" else "AI"
            print(f"  [{prefix}] {entry.text}")


def main():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    parser = argparse.ArgumentParser(description="AI-powered phone call via OpenAI Realtime API")
    parser.add_argument("number", nargs="?", default=None, help="Phone number to call (E.164 format)")
    parser.add_argument("--listen", action="store_true", help="Listen for incoming calls and auto-answer")
    parser.add_argument(
        "-i",
        "--instructions",
        default=None,
        help="System instructions for the AI",
    )
    parser.add_argument("--voice", default="cedar", help="Voice: alloy, ash, ballad, coral, echo, sage, shimmer, verse")
    parser.add_argument("--language", default="ar", help="Language code (default: ar)")
    parser.add_argument("--model", default="gpt-realtime-1.5", help="OpenAI model")
    parser.add_argument("--timeout", type=int, default=90, help="Call answer timeout (seconds)")
    parser.add_argument("--max-duration", type=float, default=300, help="Max call duration in seconds (default: 300)")
    args = parser.parse_args()

    if not args.number and not args.listen:
        parser.error("Either provide a phone number or use --listen")

    if args.listen:
        asyncio.run(run_listen_mode(args))
    else:
        asyncio.run(run_ai_call(args))


if __name__ == "__main__":
    main()
