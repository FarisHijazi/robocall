#!/usr/bin/env python3
"""The phone's HTTP API, for other services (Sahalat): SMS and calls.

    POST /sms        {"to": "+9665XXXXXXXX", "text": "..."} -> 200 {"id", "state": "sent" | "pending"}
    GET  /sms/{id}   {"id", "state": "sent" | "pending" | "failed"}
    POST /calls      the call contract of the voice agent on this machine (humain-phone), passed on unchanged:
                     it owns the phone line, so there is one dialler and one lock
    GET  /health     {"phone", "in_call", "sms_today", "sms_per_day", "sms_arrives": true | false | null (not checked)}

Bearer ROBOCALL_API_TOKEN on everything. /sms answers 429 over the limits, 503 when the phone certainly did not send
(so the caller can use another provider at once), 504 when that is unknown. With ROBOCALL_SMS_OWN set (the sending SIM's
own number) the SIM must prove itself: `sms.arrives`, 503 until a check passes. An old check is made again after the
answer, never before it: callers wait only a few seconds. A text that hangs makes any check old.
Logs never hold a number or a text.

    uv run python api.py
"""

import json
import logging
import os
import re
import secrets
import subprocess
import threading
import time
from pathlib import Path

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

import sms
from robocall import RobocallError

log = logging.getLogger("robocall.api")

TOKEN = os.environ.get("ROBOCALL_API_TOKEN", "")
SUB_ID = int(os.environ.get("ROBOCALL_SMS_SUB") or 0)  # the SIM that sends; 0 = SMS off
PER_DAY = int(os.environ.get("ROBOCALL_SMS_PER_DAY") or 40)  # the operator may block a SIM that sends many
GAP_S = float(os.environ.get("ROBOCALL_SMS_GAP_S") or 20)
OWN = os.environ.get("ROBOCALL_SMS_OWN", "")  # the sending SIM's own number; empty = never check that texts arrive
PROVEN_S, RETRY_S = (
    8 * 3600,
    7200,
)  # how long a passed and a failed check hold; each check is one SMS of the day's limit
COUNT = Path(os.environ.get("ROBOCALL_STATE_DIR") or Path.home() / ".local/state/robocall") / "sms.json"
CHECK = COUNT.with_name("sms_check.json")
CALLS_URL = os.environ.get("ROBOCALL_CALLS_URL", "http://127.0.0.1:8110/calls")
CALLS_TOKEN = os.environ.get("ROBOCALL_CALLS_TOKEN", "")
SAUDI = re.compile(r"\+9665\d{8}")
_line = threading.Lock()  # one SMS at a time


def _error(status: int, why: str) -> JSONResponse:
    return JSONResponse({"error": why}, status_code=status)


def _today() -> dict:
    day = int(time.time() + 3 * 3600) // 86400  # a Riyadh day
    try:
        rec = json.loads(COUNT.read_text())
    except FileNotFoundError:
        rec = {}
    return rec if rec.get("day") == day else {"day": day, "n": 0, "last": rec.get("last", 0)}


def _checked() -> dict:
    try:
        return json.loads(CHECK.read_text())
    except FileNotFoundError:
        return {"ok": None, "at": 0}


def _old(last: dict) -> bool:
    return time.time() - last["at"] >= (PROVEN_S if last["ok"] else RETRY_S)


def _check() -> None:
    """The SIM's self-check, unless a request just before this one made it."""
    with _line:
        rec = _today()
        if not _old(_checked()) or rec["n"] >= PER_DAY:
            return
        COUNT.parent.mkdir(parents=True, exist_ok=True)
        COUNT.write_text(json.dumps({**rec, "n": rec["n"] + 1}))
        try:
            ok = sms.arrives(OWN, SUB_ID)
        except (RobocallError, subprocess.TimeoutExpired) as e:  # says nothing about the SIM
            log.warning("sms: self check not made (%s)", type(e).__name__)
            return
        CHECK.write_text(json.dumps({"ok": ok, "at": time.time()}))
        log.info("sms: self check %s, number %d today", "arrived" if ok else "did NOT arrive", rec["n"] + 1)


def _send(to: str, text: str) -> JSONResponse:
    if not _line.acquire(blocking=False):
        return _error(429, "another SMS is being sent")
    try:
        rec = _today()
        if rec["n"] >= PER_DAY:
            return _error(429, "today's limit is reached")
        if time.time() - rec["last"] < GAP_S:
            return _error(429, "too soon after the last one")
        COUNT.parent.mkdir(parents=True, exist_ok=True)
        if OWN and not _checked()["ok"]:
            return _error(503, "texts from this SIM are not arriving")
        COUNT.write_text(json.dumps({**rec, "n": rec["n"] + 1, "last": time.time()}))  # counted before it leaves
        message, state = sms.send(to, text, SUB_ID)
        if OWN and state != "sent":  # a text that hangs is the first sign of a stopped SIM: check now
            CHECK.write_text(json.dumps({**_checked(), "at": 0}))
    except subprocess.TimeoutExpired:
        log.warning("sms: adb did not answer in time")
        return _error(504, "the phone did not answer, it may have sent")
    except RobocallError as e:
        log.warning("sms: not sent (%s)", type(e).__name__)
        return _error(503, str(e) if isinstance(e, sms.SMSError) else "the phone is not connected")
    finally:
        _line.release()
    log.info("sms: %s, number %d today", state, rec["n"] + 1)
    return _error(503, "the network refused it") if state == "failed" else JSONResponse({"id": message, "state": state})


async def post_sms(request: Request) -> JSONResponse:
    try:
        body = await request.json()
        to, text = str(body["to"]), str(body["text"])
    except (ValueError, KeyError, TypeError):
        return _error(400, "body: {to, text}")
    if not SAUDI.fullmatch(to):
        return _error(400, "to: a Saudi mobile, +9665XXXXXXXX")
    if not 0 < len(text) <= 70:
        return _error(400, "text: 1 to 70 characters, one SMS")
    if not SUB_ID:
        return _error(503, "SMS is off: ROBOCALL_SMS_SUB is not set")
    answer = await run_in_threadpool(_send, to, text)
    if OWN and _old(_checked()):
        answer.background = BackgroundTask(_check)
    return answer


def get_sms(request: Request) -> JSONResponse:
    try:
        state = sms.state(request.path_params["id"])
    except (RobocallError, subprocess.TimeoutExpired):
        return _error(503, "the phone is not connected")
    return JSONResponse({"id": request.path_params["id"], "state": state}) if state else _error(404, "no such SMS")


async def post_calls(request: Request) -> Response:
    if not CALLS_TOKEN:
        return _error(503, "calls are off: ROBOCALL_CALLS_TOKEN is not set")
    async with httpx.AsyncClient(timeout=httpx.Timeout(900, connect=5)) as c:  # it answers when the call ends
        try:
            r = await c.post(
                CALLS_URL,
                content=await request.body(),
                headers={"Authorization": f"Bearer {CALLS_TOKEN}", "Content-Type": "application/json"},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return _error(503, "the voice agent is not running")
        except httpx.HTTPError:  # it may be on the line, so never the 5xx that means "not dialled"
            return _error(409, "lost the voice agent during the call, ask again with the same request_id")
    return Response(r.content, r.status_code, media_type="application/json")


def health(request: Request) -> JSONResponse:
    try:
        phone, busy = True, sms.in_call()
    except (RobocallError, subprocess.TimeoutExpired):
        phone, busy = False, None
    return JSONResponse(
        {
            "phone": phone,
            "in_call": busy,
            "sms_today": _today()["n"],
            "sms_per_day": PER_DAY,
            "sms_arrives": _checked()["ok"],
        }
    )


class Bearer:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            given = Request(scope).headers.get("authorization", "")
            if not TOKEN or not secrets.compare_digest(given.encode(), f"Bearer {TOKEN}".encode()):
                return await _error(401, "unauthorized")(scope, receive, send)
        await self.app(scope, receive, send)


app = Bearer(
    Starlette(
        routes=[
            Route("/sms", post_sms, methods=["POST"]),
            Route("/sms/{id:int}", get_sms),
            Route("/calls", post_calls, methods=["POST"]),
            Route("/health", health),
        ]
    )
)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    port = int(os.environ.get("ROBOCALL_API_PORT") or 8120)
    uvicorn.run(app, host=os.environ.get("ROBOCALL_API_HOST", "0.0.0.0"), port=port)
