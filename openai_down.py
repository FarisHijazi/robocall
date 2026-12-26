"""OpenAI's voice failed on a call: the recorded message for the other person, and the WhatsApp alert.

Standard library only and the audio is on disk, so it works when OpenAI, the TTS and the network do not.
The same file and audio live in FarisHijazi/robocall (incoming calls) and in agent-chatbot-poc
voice-agent/phone (outgoing calls): change both.

ar: المعذرة، هذي رسالة مسجلة. صار عندنا خلل فني، وما نقدر نكمل المكالمة الحين. بنرجع نتواصل معك إن شاء الله.
    شكراً لك، ومع السلامة.
en: Sorry, this is a recorded message. We have a technical problem and can't continue this call right now.
    We will get back in touch with you. Thank you, and goodbye.
"""

import json
import logging
import os
import re
import threading
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("openai-down")

CONNECT_S = 6.0  # OpenAI not reached for this long, at the start or mid-call = it is down
ALERT_RETRY_S = (0, 60, 300, 900)  # the network that lost OpenAI may have lost WhatsApp too


def message(heard: str = "") -> bytes:
    """The recorded message, 16 kHz mono s16le: English only when all the other person said (`heard`) is English."""
    english = re.search(r"[A-Za-z]", heard) and not re.search(r"[\u0600-\u06FF]", heard)
    return (Path(__file__).parent / f"openai_down_{'en' if english else 'ar'}.pcm").read_bytes()


def _setting(name: str) -> str:
    """From the environment, else ~/.env (where the phone VM keeps WAHA_*)."""
    if name in os.environ:
        return os.environ[name]
    env = Path.home() / ".env"
    found = re.search(rf"^{name}=(.*)$", env.read_text(), re.M) if env.exists() else None
    return found.group(1).strip().strip("\"'") if found else ""


def _send(text: str) -> None:
    for wait in ALERT_RETRY_S:
        time.sleep(wait)
        try:
            body = {"session": "default", "chatId": _setting("WAHA_CHAT_ID"), "text": text}
            request = urllib.request.Request(
                _setting("WAHA_BASE_URL").rstrip("/") + "/api/sendText",
                json.dumps(body).encode(),
                {
                    "Content-Type": "application/json",
                    "X-Api-Key": _setting("WAHA_API_KEY"),
                    "User-Agent": "phone-agent",
                },
            )
            urllib.request.urlopen(request, timeout=20).close()
            return
        except (OSError, ValueError) as exc:
            log.error("WhatsApp alert not sent: %s", type(exc).__name__)


def alert(who: str, why: str) -> None:
    """Tell Faris on WhatsApp who to call back. In the background: the phone line does not wait for it."""
    text = f"🚨 Phone agent: OpenAI voice failed ({why}). {who} heard the recorded message; call them back."
    log.error(text)
    threading.Thread(target=_send, args=(text,)).start()
