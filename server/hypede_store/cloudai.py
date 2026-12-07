"""Облачный помощник HypeDE: чат через NVIDIA NIM с дневными лимитами.

Ключ NVIDIA лежит только на сервере (NVIDIA_API_KEY). Программа на
компьютере ходит сюда с токеном входа, а ответ приходит потоком SSE:
data: {"delta": "..."} ... data: {"done": true, "usage": {...}} или
data: {"error": "..."}. Счётчики — на день по UTC, в ai/usage/<день>/<id>.json.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

from fastapi import Depends, HTTPException, Request
from fastapi.responses import StreamingResponse

SYSTEM = (
    "You are HypeDE Cloud, the assistant of HypeDE: a Chrome OS-style desktop on GNOME Shell for Arch Linux, "
    "CachyOS and Arch Linux ARM (the system from the HypeDE ISO is called HypeOS). Settings live in the "
    "Settings app, programs install from the launcher (pacman and Flathub), the shelf is at the bottom. "
    "Answer in the language of the question, briefly and exactly. Give shell commands for Arch (pacman, "
    "systemctl) in code blocks and warn before anything that deletes data."
)


def _day() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _resets() -> int:
    return (int(time.time()) // 86400 + 1) * 86400


def _estimate(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def register(app, config, repo, require_user, verified, limiter) -> None:
    store = repo.s
    busy: set[str] = set()
    lock = threading.Lock()
    lim = config.ai_limits

    def key(user) -> str:
        return f"ai/usage/{_day()}/{user['id']}.json"

    def usage(user) -> dict:
        return {"messages": 0, "inputChars": 0, "outputTokens": 0, **store.get_json(key(user), {})}

    def refuse(code: str, message: str, status: int = 429):
        raise HTTPException(status, {"code": code, "message": message, "resetsAt": _resets()})

    def clean(raw) -> list[dict]:
        if not isinstance(raw, list) or not raw:
            raise HTTPException(400, "messages must be a non-empty list")
        messages = [{"role": m.get("role"), "content": str(m.get("content", ""))}
                    for m in raw[-lim["history"]:] if isinstance(m, dict)]
        if any(m["role"] not in ("user", "assistant") for m in messages) or messages[-1]["role"] != "user":
            raise HTTPException(400, "only user and assistant messages, the last one from the user")
        if len(messages[-1]["content"]) > lim["inputChars"]:
            refuse("input_chars", f"a message can be at most {lim['inputChars']} characters", 413)
        while len(messages) > 1 and sum(len(m["content"]) for m in messages) > lim["contextChars"]:
            messages.pop(0)
        return messages

    def upstream(messages: list[dict], with_usage: bool = True):
        body = {"model": config.ai_model, "messages": [{"role": "system", "content": SYSTEM}, *messages],
                "max_tokens": lim["outputTokens"], "temperature": 0.6, "stream": True}
        if with_usage:
            body["stream_options"] = {"include_usage": True}
        request = urllib.request.Request(f"{config.ai_url}/chat/completions", data=json.dumps(body).encode(),
                                         method="POST", headers={
                                             "authorization": f"Bearer {config.ai_key}",
                                             "content-type": "application/json", "accept": "text/event-stream"})
        try:
            return urllib.request.urlopen(request, timeout=120)
        except urllib.error.HTTPError as e:
            if e.code == 400 and with_usage:
                return upstream(messages, False)
            raise

    @app.get("/api/ai/limits")
    def ai_limits(user=Depends(require_user)):
        return {"available": bool(config.ai_key), "model": config.ai_model, "emailVerified": verified(user),
                "limits": lim, "used": usage(user), "resetsAt": _resets()}

    @app.post("/api/ai/chat")
    async def ai_chat(request: Request, user=Depends(require_user)):
        if not config.ai_key:
            raise HTTPException(503, "the cloud assistant is not configured on this server")
        if not verified(user):
            refuse("email", "confirm your email first", 403)
        messages = clean((await request.json()).get("messages"))
        used = usage(user)
        asked = len(messages[-1]["content"])
        if used["messages"] >= lim["messagesPerDay"]:
            refuse("messages_day", "the daily message limit is reached")
        if used["inputChars"] + asked > lim["inputCharsPerDay"]:
            refuse("input_day", "the daily input limit is reached")
        if used["outputTokens"] >= lim["outputTokensPerDay"]:
            refuse("tokens_day", "the daily answer limit is reached")
        if not limiter.allow(f"ai:{user['id']}", lim["messagesPerMinute"], 60):
            refuse("messages_minute", "too many messages in a minute, wait a little")
        with lock:
            if user["id"] in busy:
                refuse("busy", "wait for the previous answer")
            busy.add(user["id"])
        used.update(messages=used["messages"] + 1, inputChars=used["inputChars"] + asked)
        store.put_json(key(user), used)

        def stream():
            text, tokens = "", None
            try:
                with upstream(messages) as response:
                    for raw in response:
                        line = raw.decode("utf-8", "replace").strip()
                        if not line.startswith("data:") or line == "data: [DONE]":
                            continue
                        chunk = json.loads(line[5:])
                        tokens = (chunk.get("usage") or {}).get("completion_tokens", tokens)
                        delta = ((chunk.get("choices") or [{}])[0].get("delta") or {}).get("content")
                        if delta:
                            text += delta
                            yield f"data: {json.dumps({'delta': delta})}\n\n"
            except (OSError, ValueError) as e:
                if not text:
                    used.update(messages=used["messages"] - 1, inputChars=used["inputChars"] - asked)
                    store.put_json(key(user), used)
                code = getattr(e, "code", 0)
                yield f"data: {json.dumps({'error': f'the model did not answer ({code or type(e).__name__})'})}\n\n"
                return
            finally:
                with lock:
                    busy.discard(user["id"])
            used["outputTokens"] += tokens or _estimate(text)
            store.put_json(key(user), used)
            left = {"messages": lim["messagesPerDay"] - used["messages"],
                    "outputTokens": max(0, lim["outputTokensPerDay"] - used["outputTokens"])}
            yield f"data: {json.dumps({'done': True, 'usage': used, 'left': left, 'resetsAt': _resets()})}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
