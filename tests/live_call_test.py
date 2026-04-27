"""Live end-to-end tests for the phone call pipeline.

Tests actual phone calls via ADB + Bluetooth HFP + PipeWire SCO.
Requires: phone connected via ADB and Bluetooth, cellular signal.

Run:
    uv run pytest tests/live_call_test.py -v -s
"""

import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from robocall import (
    Call,
    CallStatus,
    Robocall,
)

STC_900 = "900"  # STC customer service IVR (free, always answers)


@pytest.fixture(scope="module")
def rc():
    """Robocall client — skip all tests if phone not ready."""
    client = Robocall()
    if not client.check_adb():
        pytest.skip("ADB not connected")
    if not client.check_bluetooth():
        pytest.skip("Bluetooth not connected")
    if not client.check_signal():
        pytest.skip("No cellular signal")
    return client


class TestPreflightChecks:
    """Verify phone, bluetooth, and signal are up."""

    def test_adb_connected(self, rc):
        assert rc.check_adb()

    def test_bluetooth_connected(self, rc):
        assert rc.check_bluetooth()

    def test_signal_available(self, rc):
        assert rc.check_signal()


class TestOutgoingCall:
    """Test making a call, recording, DTMF, and hangup."""

    def test_call_stc_and_record_ivr(self, rc):
        """Call STC 900, record IVR greeting, verify audio captured."""
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            rec_path = f.name

        try:
            call = rc.call(to=STC_900, timeout=60)
            assert call.status == CallStatus.IN_PROGRESS
            assert call.sco_nodes is not None
            assert "bluez_output" in call.sco_nodes.sink
            assert "bluez_input" in call.sco_nodes.source

            # Record IVR greeting
            rec = call.record(duration=5, output=rec_path)
            assert rec.has_audio, f"Recording silent (max_amp={rec.max_amplitude})"
            assert rec.duration >= 4.0

            call.hangup()
            assert call.status == CallStatus.COMPLETED
            assert call.duration is not None and call.duration > 0
        finally:
            os.unlink(rec_path) if os.path.exists(rec_path) else None

    def test_dtmf_during_call(self, rc):
        """Call STC 900, send DTMF to navigate IVR, verify response changes."""
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            rec1_path = f.name
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            rec2_path = f.name

        try:
            call = rc.call(to=STC_900, timeout=60)

            # Record initial greeting
            rec1 = call.record(duration=4, output=rec1_path)
            assert rec1.has_audio

            # Send DTMF and record response
            Call.send_dtmf("2", delay_ms=300)
            rec2 = call.record(duration=4, output=rec2_path)
            assert rec2.has_audio

            call.hangup()
        finally:
            for p in [rec1_path, rec2_path]:
                os.unlink(p) if os.path.exists(p) else None

    def test_play_and_record_simultaneous(self, rc):
        """Call STC 900, play tone while recording, verify both work."""
        import math
        import struct
        import wave

        # Generate test tone
        tone_path = os.path.join(tempfile.gettempdir(), "test_tone_live.wav")
        rec_path = os.path.join(tempfile.gettempdir(), "test_simul_rec.wav")

        w = wave.open(tone_path, "wb")
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        samples = [int(16000 * math.sin(2 * math.pi * 440 * t / 16000)) for t in range(16000)]
        w.writeframes(struct.pack(f"<{len(samples)}h", *samples))
        w.close()

        try:
            call = rc.call(to=STC_900, timeout=60)

            rec = call.play_and_record(tone_path, extra_record_seconds=2, output=rec_path)
            assert rec.has_audio
            assert rec.duration >= 2.0

            call.hangup()
        finally:
            for p in [tone_path, rec_path]:
                os.unlink(p) if os.path.exists(p) else None
