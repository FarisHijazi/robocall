"""Send an SMS from the phone's SIM over adb, with nothing installed on the phone.

Android 11 lets the adb shell call the system SMS service (`isms`). `SEND` is that service's transaction number for
`sendTextForSubscriber`, read from this phone's own framework.jar (OnePlus 6T, patch 2021-11-01); an Android update can
change it, so `send` refuses on any other Android version.
"""

import re
import secrets
import shlex
import subprocess
import time

from robocall import RobocallError, _adb

SEND, ANDROID = 5, "11"
NULL_STR, NULL_OBJ = "i32 -1", "i32 0"  # how a Parcel writes a null String and a null PendingIntent
STATES = {"2": "sent", "5": "failed"}  # content://sms `type`; anything else is still on its way


class SMSError(RobocallError):
    """The SMS was certainly not sent."""


def _shell(*words: str) -> str:
    return _adb("shell", " ".join(shlex.quote(w) for w in words), timeout=6)


def _rows(where: str) -> list[tuple[int, str]]:
    out = _shell("content", "query", "--uri", "content://sms", "--projection", "_id:type", "--where", where)
    return [(int(i), t) for i, t in re.findall(r"_id=(\d+), type=(\d+)", out)]


def in_call() -> bool:
    states = re.findall(r"mCallState=(\d)", _shell("dumpsys", "telephony.registry"))
    return not states or any(s != "0" for s in states)


def state(message_id: int) -> str | None:
    """sent | failed | pending, None for an unknown id. "sent" = the network took it, not that it arrived."""
    rows = _rows(f"_id={int(message_id)} AND type<>1")
    return STATES.get(rows[0][1], "pending") if rows else None


def send(to: str, text: str, sub_id: int, wait_s: float = 2.5) -> tuple[int | None, str]:
    """(message id, state). `sub_id` is Android's subscription id of the SIM (`adb shell dumpsys isub`).
    The caller sends one at a time: the message is found as the first new one to that number."""
    if _shell("getprop", "ro.build.version.release").strip() != ANDROID:
        raise SMSError(f"not Android {ANDROID}: check SEND first")
    if in_call():
        raise SMSError("the phone is in a call")
    last = max((i for i, _ in _rows("type<>1")), default=0)
    q = shlex.quote
    # subId, package, attribution tag, to, service centre, text, sent intent, delivery intent, keep in the outbox, id
    out = _adb(
        "shell",
        f"service call isms {SEND} i32 {int(sub_id)} s16 com.android.shell {NULL_STR} s16 {q(to)} "
        f"{NULL_STR} s16 {q(text)} {NULL_OBJ} {NULL_OBJ} i32 1 i64 0",
        timeout=6,
    )
    if not re.search(r"Parcel\(\s*00000000\s", out):
        raise SMSError("the phone refused the SMS")
    end = time.monotonic() + wait_s
    message, st = None, "pending"
    while st == "pending" and time.monotonic() < end:
        try:
            rows = _rows(f"_id>{last} AND type<>1 AND address='{to}'")
        except (RobocallError, subprocess.TimeoutExpired):  # it has left: a phone lost now does not undo that
            break
        if rows:
            message, st = rows[0][0], STATES.get(rows[0][1], "pending")
        if st == "pending":
            time.sleep(0.4)
    return message, st


def arrives(own: str, sub_id: int, wait_s: float = 5) -> bool:
    """Whether the network really delivers this SIM's texts: it texts itself and waits for that text. On 2026-12-27 the
    operator accepted every login code and delivered none, which `send` alone cannot see."""
    nonce = secrets.token_hex(3)
    if send(own, f"Self check {nonce}", sub_id)[1] == "failed":
        return False
    end = time.monotonic() + wait_s
    while not (got := bool(_rows(f"type=1 AND body LIKE '%{nonce}%'"))) and time.monotonic() < end:
        time.sleep(0.4)
    return got
