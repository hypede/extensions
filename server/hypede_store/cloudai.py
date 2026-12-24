"""Облачный помощник HypeDE: чат через monorouter.xyz с дневными лимитами.

Ключ monorouter лежит только на сервере (MONOROUTER_API_KEY). Программа на
компьютере ходит сюда с токеном входа, а ответ приходит потоком SSE:
data: {"delta": "..."} ... data: {"done": true, "usage": {...}} или
data: {"error": "...", "code": "overloaded" | "model"}. Счётчики — на день
по UTC, в ai/usage/<день>/<id>.json; общий для всех — total.json.
"""

from __future__ import annotations

import contextlib
import http.client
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

BUSY_SECONDS = 300
# Необязательные поля запроса: счёт токенов и ответ без рассуждений
EXTRAS = {"stream_options": {"include_usage": True}, "reasoning_effort": "none"}


class _Answer(StreamingResponse):
    """Закрывает поток сразу, как ушёл клиент: тогда же считаются токены."""

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with contextlib.suppress(ValueError):
                self.source.close()


def _day() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _resets() -> int:
    return (int(time.time()) // 86400 + 1) * 86400


def _estimate(text: str) -> int:
    return max(1, len(text) // 4) if text else 0


def register(app, config, repo, require_user, verified, limiter, read_json) -> None:
    store = repo.s
    busy: dict[str, float] = {}  # id → когда перестать ждать прошлый ответ
    lock = threading.Lock()
    lim = config.ai_limits

    def usage(who: str, day: str) -> dict:
        return {"messages": 0, "inputChars": 0, "outputTokens": 0, **store.get_json(f"ai/usage/{day}/{who}.json", {})}

    def spend(who: str, day: str, **amounts) -> dict:
        """Прибавить к счётчикам человека и всего сервера."""
        with lock:
            for name in ("total", who):
                used = usage(name, day)
                used.update({k: used[k] + n for k, n in amounts.items()})
                store.put_json(f"ai/usage/{day}/{name}.json", used)
        return used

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

    def upstream(messages: list[dict], extras: dict = EXTRAS):
        body = {"model": config.ai_model, "messages": [{"role": "system", "content": SYSTEM}, *messages],
                "max_tokens": lim["outputTokens"], "temperature": 0.6, "stream": True, **extras}
        request = urllib.request.Request(f"{config.ai_url}/chat/completions", data=json.dumps(body).encode(),
                                         method="POST", headers={
                                             "authorization": f"Bearer {config.ai_key}",
                                             "content-type": "application/json", "accept": "text/event-stream"})
        try:
            return urllib.request.urlopen(request, timeout=120)
        except urllib.error.HTTPError as e:
            if e.code in (400, 422) and extras:
                return upstream(messages, {})
            raise

    @app.get("/api/ai/limits")
    def ai_limits(user=Depends(require_user)):
        return {"available": bool(config.ai_key), "model": config.ai_model, "emailVerified": verified(user),
                "limits": lim, "used": usage(user["id"], _day()), "resetsAt": _resets()}

    @app.post("/api/ai/chat")
    async def ai_chat(request: Request, user=Depends(require_user)):
        if not config.ai_key:
            raise HTTPException(503, "the cloud assistant is not configured on this server")
        if not verified(user):
            refuse("email", "confirm your email first", 403)
        messages = clean((await read_json(request)).get("messages"))
        uid, day = user["id"], _day()
        # Модель читает весь разговор, а не только последнее сообщение.
        asked = sum(len(m["content"]) for m in messages)
        if not limiter.allow(f"ai:{uid}", lim["messagesPerMinute"], 60):
            refuse("messages_minute", "too many messages in a minute, wait a little")
        with lock:
            if busy.get(uid, 0) > time.monotonic():
                refuse("busy", "wait for the previous answer")
            busy[uid] = time.monotonic() + BUSY_SECONDS
        try:
            used = usage(uid, day)
            if used["messages"] >= lim["messagesPerDay"]:
                refuse("messages_day", "the daily message limit is reached")
            if used["inputChars"] + asked > lim["inputCharsPerDay"]:
                refuse("input_day", "the daily input limit is reached")
            if used["outputTokens"] >= lim["outputTokensPerDay"]:
                refuse("tokens_day", "the daily answer limit is reached")
            if usage("total", day)["messages"] >= lim["serverMessagesPerDay"]:
                refuse("server_day", "the assistant is overloaded today, try again tomorrow")
            spend(uid, day, messages=1, inputChars=asked)
        except BaseException:
            busy.pop(uid, None)
            raise

        def stream():
            text, tokens, error = "", None, None
            try:
                with upstream(messages) as response:
                    for raw in response:
                        kind, _, data = raw.decode("utf-8", "replace").strip().partition(":")
                        if kind != "data" or data.strip() == "[DONE]":
                            continue
                        chunk = json.loads(data)
                        if chunk.get("error"):
                            raise ValueError("error in the stream")
                        tokens = (chunk.get("usage") or {}).get("completion_tokens", tokens)
                        delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                        text += (delta.get("reasoning_content") or "") + (delta.get("content") or "")
                        if delta.get("content"):
                            yield f"data: {json.dumps({'delta': delta['content']})}\n\n"
            except (OSError, ValueError, http.client.HTTPException) as e:
                status = getattr(e, "code", 0)
                error = {"error": f"the model did not answer ({status or type(e).__name__})",
                         "code": "overloaded" if status in (429, 503) else "model"}
            finally:  # сюда же попадает закрытое посреди ответа соединение
                refund = error and not text
                used = spend(uid, day, **({"messages": -1, "inputChars": -asked} if refund
                                          else {"outputTokens": tokens or _estimate(text)}))
                busy.pop(uid, None)
            if error:
                yield f"data: {json.dumps(error)}\n\n"
                return
            left = {"messages": lim["messagesPerDay"] - used["messages"],
                    "outputTokens": max(0, lim["outputTokensPerDay"] - used["outputTokens"])}
            yield f"data: {json.dumps({'done': True, 'usage': used, 'left': left, 'resetsAt': _resets()})}\n\n"

        source = stream()
        answer = _Answer(source, media_type="text/event-stream",
                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        answer.source = source
        return answer
