"""End-to-end test: delivery driver calls and gets apartment directions.

Uses the hungerstation_driver_example_call.wav as input, runs it through
the same STT → LLM pipeline as a real call, and verifies the AI responds
with the correct apartment details from prompt_context.md.

Run:
    uv run pytest tests/e2e_delivery_test.py -v -s
    TEST_SERVER_URL=live uv run pytest tests/e2e_delivery_test.py -v -s  # with actual APIs
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).parent.parent
WAV_FILE = PROJECT_ROOT / "hungerstation_driver_example_call.wav"
TRANSCRIPT_FILE = PROJECT_ROOT / "hungerstation_driver_example_call.transcript.txt"

# At least one of these should appear (building name variants)
EXPECTED_BUILDING = ["فارس", "Faris", "faris"]
EXPECTED_DOOR = ["B", "باب", "بي", "door"]
# Passcode can be digits or Arabic words (with or without taa marbuta endings)
EXPECTED_PASSCODE = [
    "778899",
    "٧٧٨٨٩٩",
    "سبعة سبعة ثمانية ثمانية تسعة تسعة",
    "سبع سبع ثمان ثمان تسع تسع",
    "سبع سبع ثمانية ثمانية تسع تسع",
]


def _load_api_key() -> str:
    key = os.environ.get("OPENAI_API_KEY", "")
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


# === Test: Whisper transcription accuracy ===


@pytest.mark.skipif(not _load_api_key(), reason="No OPENAI_API_KEY")
def test_whisper_transcribes_driver_call():
    """Verify Whisper can transcribe the delivery driver audio."""
    import openai

    client = openai.OpenAI(api_key=_load_api_key())

    with open(WAV_FILE, "rb") as f:
        result = client.audio.transcriptions.create(
            model="gpt-4o-transcribe",
            file=f,
        )

    transcript = result.text.lower()
    print(f"\nWhisper transcript: {result.text}")

    # Should contain key phrases from the driver
    assert any(w in transcript for w in ["سلام", "هنقر", "hunger", "مندوب", "توصيل"]), (
        f"Transcript doesn't mention delivery/hungerstation: {result.text}"
    )


# === Test: Claude responds with apartment details ===


@pytest.mark.skipif(not _load_api_key(), reason="No OPENAI_API_KEY")
def test_claude_gives_apartment_directions():
    """Verify Claude responds with correct apartment details when driver calls."""
    from claude_call import build_system_prompt

    # Use the known transcript (not Whisper — isolates the LLM test)
    driver_lines = TRANSCRIPT_FILE.read_text().strip().splitlines()

    system_prompt = build_system_prompt()

    # Simulate the conversation
    conversation = ""
    for line in driver_lines:
        line = line.strip()
        if line:
            conversation += f"User: {line}\n"

    prompt = (
        f"You are in a live phone call. Here is the conversation so far:\n\n"
        f"{conversation}\n"
        f"Respond as the Assistant. Be concise, natural, same language as user.\n\n"
        f"System prompt:\n{system_prompt}\n\n"
        f"Your response (just the text, no prefix):"
    )

    result = subprocess.run(
        ["claude", "-p", prompt, "--output-format", "json"],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, f"Claude failed: {result.stderr[:200]}"

    output = json.loads(result.stdout)
    response = output.get("result", "")
    print(f"\nClaude response: {response}")

    response_lower = response.lower()

    # Check passcode (may be digits or Arabic words)
    assert any(p in response for p in EXPECTED_PASSCODE), (
        "Missing door passcode (778899 or Arabic equivalent) in response"
    )

    # Check building name
    assert any(b.lower() in response_lower for b in EXPECTED_BUILDING), "Missing building name (Faris/فارس) in response"

    # Check door
    assert any(d.lower() in response_lower for d in EXPECTED_DOOR), "Missing door B reference in response"


# === Test: Full pipeline (Whisper + Claude) ===


@pytest.mark.skipif(not _load_api_key(), reason="No OPENAI_API_KEY")
def test_full_pipeline_whisper_then_claude():
    """Full pipeline: transcribe audio with Whisper, then get Claude response."""
    import openai

    from claude_call import build_system_prompt

    client = openai.OpenAI(api_key=_load_api_key())

    # Step 1: Transcribe
    with open(WAV_FILE, "rb") as f:
        whisper_result = client.audio.transcriptions.create(model="gpt-4o-transcribe", file=f)

    transcript = whisper_result.text
    print(f"\nWhisper: {transcript}")

    # Step 2: Claude response
    system_prompt = build_system_prompt()
    prompt = (
        f"You are in a live phone call. The caller just said:\n\n"
        f"User: {transcript}\n\n"
        f"Respond as the Assistant. Be concise, natural, same language as user.\n\n"
        f"System prompt:\n{system_prompt}\n\n"
        f"Your response (just the text, no prefix):"
    )

    result = subprocess.run(
        ["claude", "-p", prompt, "--output-format", "json"],
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 0, f"Claude failed: {result.stderr[:200]}"
    output = json.loads(result.stdout)
    response = output.get("result", "")
    print(f"Claude: {response}")

    # Verify apartment details are in the response
    assert any(p in response for p in EXPECTED_PASSCODE), "Missing passcode in full pipeline response"
    assert any(b.lower() in response.lower() for b in EXPECTED_BUILDING), (
        "Missing building name in full pipeline response"
    )
