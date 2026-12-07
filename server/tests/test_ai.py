"""Тесты облачного помощника: NVIDIA NIM подменяется заглушкой."""

import base64
import io
import json

import pytest
from fastapi.testclient import TestClient

from hypede_store import cloudai
from hypede_store.app import create_app
from hypede_store.config import AI_LIMITS, Config
from test_api import H, make_client, register  # noqa: F401


class Upstream:
    def __init__(self, monkeypatch, parts=("При", "вет"), usage=7, fail=None):
        self.calls = []

        def urlopen(request, timeout=0):
            self.calls.append((request.full_url, dict(request.header_items()), json.loads(request.data)))
            if fail:
                raise fail
            lines = [{"choices": [{"delta": {"reasoning_content": "hmm"}}]}]
            lines += [{"choices": [{"delta": {"content": p}}]} for p in parts]
            lines.append({"choices": [], "usage": {"completion_tokens": usage}})
            body = "".join(f"data: {json.dumps(line)}\n\n" for line in lines) + "data: [DONE]\n\n"
            return io.BytesIO(body.encode())
        monkeypatch.setattr(cloudai.urllib.request, "urlopen", urlopen)


@pytest.fixture()
def make_ai(tmp_path):
    def make(**limits):
        config = Config(data=tmp_path, origins=[], moderators=[], public_url="http://testserver", clamav="",
                        secret="test-secret", ai_key="nvapi-test", ai_limits={**AI_LIMITS, **limits})
        return TestClient(create_app(config))
    return make


def events(response):
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def ask(client, text="Привет", history=()):
    return client.post("/api/ai/chat", headers=H, json={"messages": [*history, {"role": "user", "content": text}]})


def test_chat_streams_and_counts(make_ai, monkeypatch):
    upstream = Upstream(monkeypatch)
    client = make_ai()
    assert ask(client).status_code == 401
    register(client, "alice")
    out = events(ask(client))
    assert [e["delta"] for e in out if "delta" in e] == ["При", "вет"]
    assert out[-1]["done"] and out[-1]["usage"] == {"messages": 1, "inputChars": 6, "outputTokens": 7}
    url, headers, body = upstream.calls[0]
    assert url.endswith("/chat/completions") and headers["Authorization"] == "Bearer nvapi-test"
    assert body["messages"][0]["role"] == "system" and body["max_tokens"] == AI_LIMITS["outputTokens"]
    used = client.get("/api/ai/limits").json()
    assert used["available"] and used["used"]["messages"] == 1 and used["limits"]["messagesPerDay"] == 50


def test_limits(make_ai, monkeypatch):
    Upstream(monkeypatch)
    client = make_ai(messagesPerDay=2, inputChars=10, outputTokensPerDay=100)
    register(client, "bob")
    r = ask(client, "x" * 11)
    assert r.status_code == 413 and r.json()["detail"]["code"] == "input_chars"
    assert ask(client).status_code == 200 and ask(client).status_code == 200
    r = ask(client)
    assert r.status_code == 429 and r.json()["detail"]["code"] == "messages_day"
    bad = client.post("/api/ai/chat", headers=H, json={"messages": [{"role": "system", "content": "x"}]})
    assert bad.status_code == 400


def test_context_is_trimmed(make_ai, monkeypatch):
    upstream = Upstream(monkeypatch)
    client = make_ai(contextChars=30)
    register(client, "carol")
    old = [{"role": "user", "content": "a" * 20}, {"role": "assistant", "content": "b" * 20}]
    ask(client, "вопрос", old)
    assert [m["content"] for m in upstream.calls[0][2]["messages"][1:]] == ["b" * 20, "вопрос"]


def test_failure_refunds_message(make_ai, monkeypatch):
    Upstream(monkeypatch, fail=OSError("down"))
    client = make_ai()
    register(client, "dave")
    assert "error" in events(ask(client))[-1]
    assert client.get("/api/ai/limits").json()["used"]["messages"] == 0


def test_without_key(make_client):
    client = make_client()
    register(client, "erin")
    assert ask(client).status_code == 503
    assert client.get("/api/ai/limits").json()["available"] is False


def test_device_login_lasts_longer(make_client):
    client = make_client()
    register(client, "frank")
    short = client.post("/api/auth/login", headers=H, json={"login": "frank", "password": "correct horse battery"})
    long = client.post("/api/auth/login", headers=H, json={"login": "frank", "password": "correct horse battery",
                                                            "device": True})
    expiry = lambda r: int(base64.urlsafe_b64decode(r.json()["token"].split(".")[0] + "==").split(b".")[2])
    assert expiry(long) - expiry(short) > 300 * 86400
