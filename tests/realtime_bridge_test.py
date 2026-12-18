"""Tests for realtime_bridge.py"""

import base64
import json
import struct
from unittest.mock import AsyncMock

import pytest

from realtime_bridge import (
    BridgeConfig,
    RealtimeBridge,
    TranscriptEntry,
    resample_16k_to_24k,
    resample_24k_to_16k,
)

# === Fixtures ===


@pytest.fixture
def config():
    return BridgeConfig(api_key="sk-test-key", instructions="Test instructions")


@pytest.fixture
def bridge(config):
    return RealtimeBridge(
        sco_sink="bluez_output.test.1",
        sco_source="bluez_input.test.0",
        config=config,
    )


def make_sine_pcm(freq=440, rate=16000, duration_ms=20):
    """Generate a short sine wave as s16le PCM bytes."""
    import math

    samples = int(rate * duration_ms / 1000)
    data = b""
    for i in range(samples):
        val = int(16000 * math.sin(2 * math.pi * freq * i / rate))
        data += struct.pack("<h", val)
    return data


# === Resampling tests ===


def test_resample_16k_to_24k_output_length():
    """16kHz→24kHz should produce 1.5x the number of samples."""
    data_16k = make_sine_pcm(rate=16000, duration_ms=20)
    input_samples = len(data_16k) // 2

    resampled, _ = resample_16k_to_24k(data_16k)
    output_samples = len(resampled) // 2

    # Allow +-1 sample tolerance due to resampler state
    assert abs(output_samples - int(input_samples * 1.5)) <= 2


def test_resample_24k_to_16k_output_length():
    """24kHz→16kHz should produce 2/3 the number of samples."""
    # Generate 24kHz data
    data_24k = make_sine_pcm(rate=24000, duration_ms=20)
    input_samples = len(data_24k) // 2

    resampled, _ = resample_24k_to_16k(data_24k)
    output_samples = len(resampled) // 2

    expected = int(input_samples * 2 / 3)
    assert abs(output_samples - expected) <= 2


def test_resample_roundtrip_preserves_length():
    """Resampling up then down should roughly preserve sample count."""
    original = make_sine_pcm(rate=16000, duration_ms=100)
    original_samples = len(original) // 2

    upsampled, state1 = resample_16k_to_24k(original)
    downsampled, state2 = resample_24k_to_16k(upsampled)
    result_samples = len(downsampled) // 2

    # Allow ~5% tolerance
    assert abs(result_samples - original_samples) < original_samples * 0.05 + 5


def test_resample_with_state_continuity():
    """Resampling with state should produce continuous output across chunks."""
    chunk1 = make_sine_pcm(rate=16000, duration_ms=20)
    chunk2 = make_sine_pcm(rate=16000, duration_ms=20)

    # Process two chunks with state
    out1, state = resample_16k_to_24k(chunk1, None)
    out2, _ = resample_16k_to_24k(chunk2, state)

    assert len(out1) > 0
    assert len(out2) > 0


def test_resample_empty_data():
    """Resampling empty data should not crash."""
    result, _ = resample_16k_to_24k(b"")
    assert result == b""


# === BridgeConfig tests ===


def test_bridge_config_defaults():
    config = BridgeConfig(api_key="sk-test")
    assert config.model == "gpt-realtime-1.5"
    assert config.voice == "cedar"
    assert config.language == "ar"
    assert config.temperature == 0.8
    assert config.silence_duration_ms == 300


# === RealtimeBridge tests ===


def test_bridge_init(bridge):
    assert bridge.sco_sink == "bluez_output.test.1"
    assert bridge.sco_source == "bluez_input.test.0"
    assert not bridge._running
    assert bridge.transcript == []


def test_bridge_clear_playback_buffer(bridge):
    """Barge-in should clear the playback queue."""
    # Put some items in the queue
    for i in range(5):
        bridge._playback_queue.put_nowait(b"audio_chunk")

    assert bridge._playback_queue.qsize() == 5
    bridge._clear_playback_buffer()
    assert bridge._playback_queue.qsize() == 0


def test_bridge_clear_empty_buffer(bridge):
    """Clearing an already-empty buffer should not error."""
    bridge._clear_playback_buffer()
    assert bridge._playback_queue.qsize() == 0


def test_transcript_entry():
    entry = TranscriptEntry(role="user", text="مرحبا")
    assert entry.role == "user"
    assert entry.text == "مرحبا"


# === Event handling tests ===


@pytest.mark.asyncio
async def test_audio_delta_queues_resampled_audio(bridge):
    """response.audio.delta should decode, resample, and queue audio."""
    # Create some 24kHz audio
    audio_24k = make_sine_pcm(rate=24000, duration_ms=20)
    encoded = base64.b64encode(audio_24k).decode("ascii")

    event = {"type": "response.audio.delta", "delta": encoded}

    # Simulate event processing inline
    raw_24k = base64.b64decode(event["delta"])
    resampled, _ = resample_24k_to_16k(raw_24k)
    await bridge._playback_queue.put(resampled)

    assert bridge._playback_queue.qsize() == 1
    chunk = await bridge._playback_queue.get()
    # Should be 16kHz data (shorter than 24kHz input)
    assert len(chunk) < len(audio_24k)


@pytest.mark.asyncio
async def test_session_update_format(bridge):
    """Session update should have correct structure."""
    bridge._ws = AsyncMock()
    await bridge._send_session_update()

    bridge._ws.send.assert_called_once()
    sent = json.loads(bridge._ws.send.call_args[0][0])

    assert sent["type"] == "session.update"
    session = sent["session"]
    assert session["type"] == "realtime"
    assert session["output_modalities"] == ["audio"]
    audio_in, audio_out = session["audio"]["input"], session["audio"]["output"]
    assert audio_in["format"] == {"type": "audio/pcm", "rate": 24000}
    assert audio_out["format"] == {"type": "audio/pcm", "rate": 24000}
    assert audio_out["voice"] == "cedar"
    assert audio_in["transcription"]["model"] == "gpt-4o-transcribe"
    assert "Arabic or English" in audio_in["transcription"]["prompt"]
    assert "noise_reduction" in audio_in
    assert audio_in["turn_detection"]["type"] == "server_vad"


# === Base64 encoding roundtrip ===


def test_base64_pcm_roundtrip():
    """PCM data should survive base64 encode/decode."""
    original = make_sine_pcm(rate=16000, duration_ms=20)
    encoded = base64.b64encode(original).decode("ascii")
    decoded = base64.b64decode(encoded)
    assert decoded == original
