"""Проверки безопасности: права, блокировка, тяжёлые файлы, лимиты."""

import asyncio
import io
import json
import struct
import threading
import time
import zipfile
import zlib

import httpx
import pytest
from PIL import Image

from hypede_store import checks, mail
from hypede_store.config import Config
from hypede_store.repo import StaleUser
from test_ai import Upstream, ask, make_ai  # noqa: F401
from test_api import H, extension_zip, make_client, moderator, png, register, sign_in, theme_json, upload  # noqa: F401


def published(make_client, kind="extension", data=None, handle="dev", **kw):
    author, boss = make_client(), moderator(make_client)
    register(author, handle)
    item = upload(author, kind, data or extension_zip(), **kw).json()["item"]
    r = boss.post(f"/api/mod/versions/{item['id']}-1/approve", headers=H, json={})
    assert r.status_code == 200, r.text
    return author, boss, item


# Права

def test_nickname_or_email_does_not_make_a_moderator(make_client, tmp_path):
    client = make_client()
    client.app.state.config.moderators[:] = ["boss", "boss@example.org"]
    assert register(client, "boss")["moderator"] is False
    assert client.get("/api/mod/queue").status_code == 403
    client.app.state.config.moderators.append(client.app.state.repo.user_by_handle("boss")["id"])
    assert client.get("/api/me").json()["moderator"] is True


def test_slow_request_cannot_undo_ban(make_client):
    victim = make_client()
    register(victim, "slowpoke")
    repo = victim.app.state.repo
    uid = repo.user_by_handle("slowpoke")["id"]

    async def body():
        yield b'{"bio":'
        repo.ban(uid, True)  # модератор успел раньше, чем дошёл остаток запроса
        yield b' "x"}'

    async def patch():
        transport = httpx.ASGITransport(app=victim.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.patch("/api/me", content=body(), headers={
                **H, "Authorization": victim.headers["Authorization"], "Content-Length": "12"})
    assert asyncio.run(patch()).status_code == 401
    assert repo.user(uid)["banned"] is True and repo.user(uid)["bio"] == ""
    with pytest.raises(StaleUser):
        repo.update_user({"id": uid, "epoch": 0}, avatar="")


def test_banned_author_disappears(make_client):
    author, boss, item = published(make_client)
    anon = make_client()
    page, file = f"/api/items/extension/{item['slug']}", f"/api/items/{item['id']}/download"
    assert anon.get(page).status_code == anon.get(file).status_code == 200
    boss.post("/api/mod/users/dev/ban", headers=H, json={})
    assert anon.get(page).status_code == anon.get(file).status_code == 404
    assert boss.get(file).status_code == 200
    boss.post("/api/mod/users/dev/ban", headers=H, json={"banned": False})
    assert anon.get(file).status_code == 200


def test_published_card_changes_after_review(make_client):
    author, boss, item = published(make_client)
    anon, page = make_client(), f"/api/items/extension/{item['slug']}"
    edit = {"name": "HypeDE Official", "homepage": "https://evil.example"}

    def patch(**kw):
        return author.patch(f"/api/items/{item['id']}", headers=H, **kw)
    assert patch(data=edit, files={"preview": ("p.png", png((20, 20)))}).json()["draft"]["name"] == "HypeDE Official"
    assert anon.get(page).json()["name"] == "Big Clock" and "draft" not in anon.get(page).json()

    todo = boss.get("/api/mod/queue").json()["queue"]
    assert len(todo) == 1 and todo[0]["name"] == "HypeDE Official" and todo[0]["pending"]["id"] == f"{item['id']}-0"
    assert {"file": "name", "line": 0, "what": "changed by the author, was", "code": "Big Clock"} in \
        todo[0]["pending"]["report"]["warnings"]
    anon.app.state.config.scan_token = "scan"
    assert anon.get("/api/scan/queue", headers={"Authorization": "Bearer scan"}).json()["versions"] == []
    boss.post(f"/api/mod/versions/{item['id']}-0/reject", headers=H, json={"note": "not official"})
    assert anon.get(page).json()["name"] == "Big Clock" and boss.get("/api/mod/queue").json()["queue"] == []
    assert anon.get(todo[0]["preview"].replace("http://testserver", "")).status_code == 404

    patch(data={"summary": "Better"})
    boss.post(f"/api/mod/versions/{item['id']}-0/approve", headers=H, json={})
    shown = anon.get(page).json()
    assert shown["summary"] == "Better" and anon.get(shown["preview"].replace("http://testserver", "")).status_code == 200


def test_uuid_belongs_to_the_approved_extension(make_client):
    squatter = make_client()
    register(squatter, "squatter")
    first = upload(squatter, "extension", extension_zip()).json()["item"]
    author, boss, item = published(make_client, handle="author")
    r = boss.post(f"/api/mod/versions/{first['id']}-1/approve", headers=H, json={})
    assert r.status_code == 409
    squatter.delete(f"/api/items/{first['id']}", headers=H)
    assert squatter.app.state.repo.uuid_owner("clock@example.org") == item["id"]
    assert upload(squatter, "extension", extension_zip("clock@example.org\n")).status_code == 400


# Файлы

def png_header(width, height):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\0" * 1000)) + chunk(b"IEND", b""))


def test_huge_picture_is_refused_before_decoding(monkeypatch):
    monkeypatch.setattr(Image.Image, "load", lambda self: pytest.fail("the picture was decoded"))
    with pytest.raises(checks.CheckError, match="too large"):
        checks.reencode_image(png_header(6300, 6300), 256)


def test_large_webp_is_refused():
    out = io.BytesIO()
    Image.new("RGB", (3000, 2000)).save(out, "WEBP", lossless=True)
    with pytest.raises(checks.CheckError, match="WebP"):
        checks.reencode_image(out.getvalue(), 256)


def test_pictures_keep_their_look():
    assert Image.open(io.BytesIO(checks.reencode_image(png((800, 600)), 256, True))).size == (256, 256)
    assert Image.open(io.BytesIO(checks.reencode_image(png((100, 60)), 256, True))).size == (60, 60)
    assert Image.open(io.BytesIO(checks.reencode_image(png((2560, 1440)), 1280))).size == (1280, 720)
    with pytest.raises(checks.CheckError):
        checks.reencode_image(png((800, 600))[:900], 256)


def test_archive_with_false_size():
    raw = extension_zip(extra={"big.txt": "0" * 5_000_000})
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for info in src.infolist():
            z.writestr(info.filename, src.read(info))
    data = bytearray(out.getvalue())
    entry = data.rindex(b"PK\x01\x02")
    data[entry + 24:entry + 28] = struct.pack("<I", 10)
    with pytest.raises(checks.CheckError, match="broken archive"):
        checks.check_extension(bytes(data))


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_unusual_compression_is_refused(method):
    out = io.BytesIO(extension_zip())
    with zipfile.ZipFile(out, "a") as z:
        z.writestr("a.txt", "x", method)
    with pytest.raises(checks.CheckError, match="compression"):
        checks.check_extension(out.getvalue())


def test_duplicate_names_are_refused():
    out = io.BytesIO(extension_zip())
    with zipfile.ZipFile(out, "a") as z, pytest.warns(UserWarning):
        z.writestr("extension.js", "evil")
    with pytest.raises(checks.CheckError, match="same name"):
        checks.check_extension(out.getvalue())


def test_code_check_is_fast_and_keeps_lines():
    code = "let a = 1;\n\nGLib.spawn_command_line_async('x'); eval (a);\n"
    found = checks._code_warnings("x.js", code)
    assert {(w["line"], w["what"]) for w in found} == {(3, "runs programs"), (3, "runs generated code")}
    started = time.monotonic()
    checks.check_extension(extension_zip(extra={"lib.js": "\n" * 3_900_000}))
    assert time.monotonic() - started < 3
    with pytest.raises(checks.CheckError, match="code"):
        checks.check_extension(extension_zip(extra={"lib.js": "\n" * 4_300_000}))
    _, report = checks.check_extension(extension_zip(extra={"lib.js": "eval(1)\n" * 1000}))
    assert len(report["warnings"]) == checks.MAX_WARNINGS + 1 and "read all" in report["warnings"][-1]["what"]


def test_broken_requests_are_not_server_errors(make_client):
    client = make_client()
    register(client, "fuzz")
    for body in (b"[]", b"{", b"[" * 100_000):
        assert client.patch("/api/me", headers=H, content=body).status_code == 400
    assert upload(client, "theme", b"[" * 100_000).status_code == 400
    assert client.post("/api/auth/login", headers=H, json={"login": "../x", "password": "x"}).status_code == 401
    assert client.post("/api/auth/login", headers={**H, "Content-Length": "99999999"}, content=b"{}").status_code == 413


def test_check_does_not_block_other_requests(make_client, monkeypatch):
    client, started, release = make_client(), threading.Event(), threading.Event()
    register(client, "busy")

    def slow(raw, scanner=""):
        started.set()
        release.wait(5)
        raise checks.CheckError("slow")
    monkeypatch.setattr(checks, "check_theme", slow)

    async def both():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", headers={
                **H, "Authorization": client.headers["Authorization"]}) as c:
            task = asyncio.create_task(c.post("/api/items", data={"kind": "theme", "name": "x", "summary": "x",
                                                                  "accept_terms": "1"}, files={"file": ("t", b"{}")}))
            await asyncio.to_thread(started.wait, 5)
            info = await asyncio.wait_for(c.get("/api/info"), 2)
            release.set()
            return info.status_code, (await task).status_code
    assert asyncio.run(both()) == (200, 400)


# Лимиты

def test_login_limits(make_client):
    owner = make_client()
    register(owner, "target")
    codes = [owner.post("/api/auth/login", headers={**H, "X-Forwarded-For": f"203.0.113.{i}"},
                        json={"login": "target", "password": "wrong password"}).status_code for i in range(12)]
    assert codes == [401] * 10 + [429] * 2

    # С разных адресов к одному аккаунту: по нику и по почте — один счёт
    app = make_client().app

    async def attack():
        result = []
        for i in range(22):
            transport = httpx.ASGITransport(app=app, client=(f"198.51.100.{i}", 1))
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
                r = await c.post("/api/auth/login", headers=H, json={
                    "login": "target" if i % 2 else "target@example.org", "password": "wrong password"})
                result.append(r.status_code)
        return result
    assert asyncio.run(attack()) == [401] * 20 + [429] * 2


def test_whole_conversation_counts(make_ai, monkeypatch):
    Upstream(monkeypatch)
    client = make_ai(inputCharsPerDay=1000)
    register(client, "talker")
    history = [{"role": "user", "content": "a" * 400}, {"role": "assistant", "content": "b" * 400}]
    assert ask(client, "c" * 100, history).status_code == 200
    assert client.get("/api/ai/limits").json()["used"]["inputChars"] == 900
    assert ask(client, "c" * 100, history).json()["detail"]["code"] == "input_day"


def test_closed_connection_still_counts(make_ai, monkeypatch):
    Upstream(monkeypatch, parts=("a" * 400,) * 50)
    client = make_ai()
    register(client, "leaver")

    async def leave():
        sent = []

        async def receive():
            if sent and sent[-1].get("body"):
                return {"type": "http.disconnect"}
            if not sent:
                sent.append({})
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.sleep(0.01)
            return await receive()

        async def send(message):
            sent.append(message)
            if message.get("body"):
                raise OSError("client left")
        body = json.dumps({"messages": [{"role": "user", "content": "hi"}]}).encode()
        headers = [(b"x-hypede", b"1"), (b"content-length", str(len(body)).encode()),
                   (b"authorization", client.headers["Authorization"].encode())]
        try:
            await client.app({"type": "http", "method": "POST", "path": "/api/ai/chat", "raw_path": b"/api/ai/chat",
                              "query_string": b"", "headers": headers, "client": ("c", 1), "server": ("s", 80),
                              "scheme": "http", "http_version": "1.1", "root_path": ""}, receive, send)
        except BaseException:
            pass
    asyncio.run(leave())
    used = client.get("/api/ai/limits").json()["used"]
    assert used["messages"] == 1 and used["outputTokens"] >= 100
    assert ask(client).status_code == 200  # прошлый ответ не держит очередь


def test_server_wide_limit(make_ai, monkeypatch):
    Upstream(monkeypatch)
    first, second = make_ai(serverMessagesPerDay=2), make_ai(serverMessagesPerDay=2)
    register(first, "one"), register(second, "two")
    assert ask(first).status_code == ask(second).status_code == 200
    assert ask(first).json()["detail"]["code"] == "server_day"


def test_mail_has_no_foreign_text():
    config = Config(public_url="http://x")
    letter = mail.verification(config, {"handle": "bob", "display_name": "Prize! https://evil.example"}, "http://x/v")
    assert not any("evil.example" in part for part in letter)
