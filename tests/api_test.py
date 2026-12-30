"""The phone's API, with adb and the voice agent faked at their edges."""

import functools
import importlib
import json
import re
import subprocess

import httpx
import pytest
from starlette.testclient import TestClient

TO, TEXT = "+966500000001", "Your Sahalat verification code is: 1234\nرمز الدخول إلى سهالات"
AUTH = {"Authorization": "Bearer secret"}


@pytest.fixture
def phone(monkeypatch, tmp_path):
    """`phone.sent` = the `isms` commands; `phone.type` = what the outbox row says (2 sent, 4 on its way, 5 failed)."""
    env = {"API_TOKEN": "secret", "SMS_SUB": "5", "SMS_PER_DAY": "2", "SMS_GAP_S": "0", "STATE_DIR": str(tmp_path)}
    for k, v in {**env, "CALLS_TOKEN": "calls"}.items():
        monkeypatch.setenv(f"ROBOCALL_{k}", v)
    import api
    import robocall
    import sms

    importlib.reload(api)
    p = TestClient(api.app, headers=AUTH)
    p.api, p.sent, p.type, p.call, p.android, p.error = api, [], "2", "0", "11", None
    p.lands = True

    def run(cmd, timeout=10):
        line = cmd[-1]
        out = ""
        if "getprop" in line:
            if p.error:
                raise p.error
            out = p.android
        elif "telephony.registry" in line:
            out = f"mCallState=0\nmCallState={p.call}"
        elif "isms" in line:
            p.sent.append(line)
            out = "Result: Parcel(00000000    '....')"
        elif "LIKE" in line:
            out = "Row: 0 _id=9, type=1" if p.lands and re.search(r"%(\w+)%", line)[1] in p.sent[-1] else ""
        elif "content" in line:
            rows = ["Row: 0 _id=7, type=2", *([f"Row: 1 _id=8, type={p.type}"] if p.sent else [])]
            out = "\n".join(rows[1:] if "_id>7" in line or "_id=8" in line else [] if "_id=" in line else rows)
        return subprocess.CompletedProcess(cmd, 0, out, "")

    monkeypatch.setattr(robocall, "_run", run)
    monkeypatch.setattr(sms.time, "sleep", lambda s: None)
    return p


def post(p, **body):
    return p.post("/sms", json={"to": TO, "text": TEXT, **body})


def test_an_sms_goes_out_from_the_chosen_sim_and_is_reported_sent(phone):
    r = post(phone)
    assert (r.status_code, r.json()) == (200, {"id": 8, "state": "sent"})
    who = f"i32 5 s16 com.android.shell i32 -1 s16 {TO} i32 -1 s16 "
    assert len(phone.sent) == 1 and phone.sent[0].startswith(f"service call isms 5 {who}")
    assert TEXT in phone.sent[0] and phone.sent[0].endswith("i32 0 i32 0 i32 1 i64 0")
    assert phone.get("/sms/8").json() == {"id": 8, "state": "sent"} and phone.get("/sms/99").status_code == 404


def test_a_text_is_never_run_by_the_phones_shell(phone):
    post(phone, text="1'; reboot; echo '")
    assert "s16 '1'\"'\"'; reboot; echo '\"'\"'' i32 0" in phone.sent[0]


def test_every_way_the_phone_did_not_send_is_a_503(phone):
    phone.type = "5"
    assert post(phone).status_code == 503
    n = len(phone.sent)
    phone.call = "2"
    assert post(phone).status_code == 503 and len(phone.sent) == n


def test_another_android_or_a_lost_phone_sends_nothing(phone):
    phone.android = "12"
    assert post(phone).status_code == 503
    phone.error = subprocess.TimeoutExpired("adb", 6)
    assert post(phone).status_code == 504 and phone.sent == []


def test_the_daily_limit_and_the_gap(phone, monkeypatch):
    assert [post(phone).status_code for _ in range(3)] == [200, 200, 429] and len(phone.sent) == 2
    assert phone.get("/health").json() == {
        "phone": True,
        "in_call": False,
        "sms_today": 2,
        "sms_per_day": 2,
        "sms_arrives": None,
    }
    monkeypatch.setattr(phone.api, "PER_DAY", 9)
    monkeypatch.setattr(phone.api, "GAP_S", 20)
    assert post(phone).status_code == 429


def test_a_sim_whose_texts_do_not_arrive_is_a_503_until_a_later_check_passes(phone, monkeypatch):
    monkeypatch.setattr(phone.api, "OWN", "+966500000009")
    monkeypatch.setattr(phone.api, "PER_DAY", 9)
    monkeypatch.setattr(phone.api.sms, "arrives", functools.partial(phone.api.sms.arrives, wait_s=0))
    phone.lands = False
    assert [post(phone).status_code for _ in range(2)] == [503, 503]
    assert len(phone.sent) == 1 and "+966500000009" in phone.sent[0] and TEXT not in phone.sent[0]
    assert phone.get("/health").json()["sms_arrives"] is False
    phone.lands = True
    monkeypatch.setattr(phone.api, "RETRY_S", 0)
    assert [post(phone).status_code for _ in range(3)] == [503, 200, 200]  # the check follows the 503, then it holds
    assert len(phone.sent) == 4 and phone.get("/health").json()["sms_today"] == 4


def test_an_old_check_is_made_after_the_message_never_before_it(phone, monkeypatch):
    """2026-12-28: the check came first and took over 6 s, so Sahalat had already paid another provider."""
    monkeypatch.setattr(phone.api, "OWN", "+966500000009")
    monkeypatch.setattr(phone.api, "PER_DAY", 9)
    phone.api.CHECK.write_text(json.dumps({"ok": True, "at": 0}))
    assert post(phone).status_code == 200
    assert [TO in phone.sent[0], "+966500000009" in phone.sent[1], len(phone.sent)] == [True, True, 2]


@pytest.mark.parametrize("row,left", [("2", True), ("4", False)])
def test_a_text_that_hangs_is_followed_by_a_check_at_once(phone, monkeypatch, row, left):
    """The SIM stops at about 25 texts a day: a check that passed hours ago says nothing about it."""
    monkeypatch.setattr(phone.api, "OWN", "+966500000009")
    monkeypatch.setattr(phone.api, "PER_DAY", 9)
    phone.api.CHECK.write_text(json.dumps({"ok": True, "at": phone.api.time.time()}))
    phone.type, phone.lands = row, left
    assert post(phone).json()["state"] == ("sent" if left else "pending")
    assert len(phone.sent) == (1 if left else 2) and phone.get("/health").json()["sms_arrives"] is left


def test_a_check_that_could_not_be_made_says_nothing_about_the_sim(phone, monkeypatch):
    monkeypatch.setattr(phone.api, "OWN", "+966500000009")
    phone.call = "2"
    assert post(phone).status_code == 503 and phone.get("/health").json()["sms_arrives"] is None


@pytest.mark.parametrize("bad", [{"to": "+447700900123"}, {"to": "0500000001"}, {"text": ""}, {"text": "x" * 71}])
def test_only_one_short_sms_to_a_saudi_mobile(phone, bad):
    assert post(phone, **bad).status_code == 400 and phone.sent == []


def test_nothing_without_the_token(phone, monkeypatch):
    for path in ("/sms", "/calls"):
        assert phone.post(path, json={}, headers={"Authorization": "Bearer no"}).status_code == 401
    monkeypatch.setattr(phone.api, "TOKEN", "")
    assert phone.get("/health", headers={"Authorization": "Bearer "}).status_code == 401


def test_a_call_is_handed_to_the_voice_agent_and_its_answer_comes_back(phone, monkeypatch):
    seen = []

    def agent(q):
        seen.append((str(q.url), q.headers["authorization"], json.loads(q.content)))
        return httpx.Response(409, json={"error": "the phone is on another call"})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: real(**{**k, "transport": httpx.MockTransport(agent)}))
    r = phone.post("/calls", json={"request_id": "r1"})
    assert (r.status_code, r.json()["error"]) == (409, "the phone is on another call")
    assert seen == [("http://127.0.0.1:8110/calls", "Bearer calls", {"request_id": "r1"})]


@pytest.mark.parametrize("error,status", [(httpx.ConnectError("x"), 503), (httpx.ReadError("x"), 409)])
def test_a_call_that_may_have_been_dialled_is_never_reported_as_not_dialled(phone, monkeypatch, error, status):
    def agent(q):
        raise error

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **k: real(**{**k, "transport": httpx.MockTransport(agent)}))
    assert phone.post("/calls", json={"request_id": "r1"}).status_code == status


def test_the_log_has_no_number_and_no_text(phone, caplog):
    caplog.set_level("INFO")
    post(phone)
    phone.android = "12"
    post(phone)
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("robocall"))
    assert "sms:" in ours and "0000001" not in ours and "1234" not in ours
