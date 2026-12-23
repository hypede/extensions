"""API extensions.hypede.xyz: аккаунты, расширения и темы, проверка.

Работает и на своём сервере (данные на диске), и на Vercel (данные в
Vercel Blob, см. storage.py). Сайт — статичные страницы на GitHub Pages —
ходит сюда с токеном входа в заголовке Authorization: сайт и API на разных
доменах, а куки между доменами браузеры блокируют. Изменяющие запросы
требуют ещё и заголовок X-HypeDE: 1.

Путь загрузки: автор принимает условия → файл проверяется автоматически
(checks.py; ClamAV — здесь, если он есть, или потом из GitHub Actions через
/api/scan) → версия ждёт модератора → модератор одобряет или отклоняет с
пояснением. Публично видны и скачиваются только одобренные версии; прошлая
одобренная версия остаётся доступной, пока новая на проверке.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import unicodedata

from anyio import CapacityLimiter, to_thread
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

from . import checks, cloudai, mail
from .auth import RateLimiter, check_password, hash_password, make_token, read_token
from .config import Config
from .repo import Repo, StaleUser, now
from .storage import Storage, from_env

HANDLE = re.compile(r"^[a-z0-9_-]{3,24}$")
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[^@\s]{2,24}$")
RESERVED = {"admin", "hypede", "moderator", "support", "root", "system", "api", "official", "help", "staff"}
KINDS = {"extension", "theme"}
MEDIA_NAME = re.compile(r"^[0-9a-f]+-[0-9a-f]+\.png$")
MAX_BODY = 10 * 1024 * 1024  # два файла по 4 МБ и поля формы
PUBLIC_CACHE = "public, max-age=30, s-maxage=60, stale-while-revalidate=300"

DISCLAIMER = {
    "en": "Extensions and themes are made by users. They are checked by an antivirus and by a person before "
          "they appear here, but HypeDE is not responsible for your system: you install them at your own risk.",
    "ru": "Расширения и темы создают пользователи. Прежде чем появиться здесь, они проходят проверку "
          "антивирусом и вручную, но HypeDE не несёт ответственности за вашу систему: устанавливаете вы их "
          "на свой риск.",
}


def slugify(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:48] or "item"


def create_app(config: Config | None = None, storage: Storage | None = None) -> FastAPI:
    config = config or Config()
    repo = Repo(storage or from_env(config.data))
    store = repo.s
    limiter = RateLimiter()
    # Файлы проверяются по одному: так хватает памяти, а остальные запросы не ждут.
    checking = CapacityLimiter(1)
    no_password = hash_password(secrets.token_hex(8))
    app = FastAPI(title="HypeDE Extensions API", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.config = config
    app.state.repo = repo
    app.add_middleware(CORSMiddleware, allow_origins=config.origins, allow_credentials=False,
                       allow_methods=["GET", "POST", "PATCH", "DELETE"],
                       allow_headers=["X-HypeDE", "Content-Type", "Authorization"],
                       expose_headers=["X-Checksum-SHA256", "Content-Disposition"], max_age=600)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("x-hypede") != "1":
            return JSONResponse({"error": "missing X-HypeDE header"}, status_code=403)
        if "transfer-encoding" in request.headers or int(request.headers.get("content-length") or 0) > MAX_BODY:
            return JSONResponse({"detail": "the request is too large"}, status_code=413)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = "default-src 'none'; img-src 'self'; frame-ancestors 'none'"
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(StaleUser)
    def stale_user(request: Request, error: StaleUser):
        return JSONResponse({"detail": "sign in first"}, status_code=401)

    # Помощники

    def client(request: Request) -> str:
        # Vercel сам записывает настоящий адрес, на своём сервере его определяет uvicorn (FORWARDED_ALLOW_IPS).
        vercel = request.headers.get("x-real-ip") if os.environ.get("VERCEL") else ""
        return vercel or (request.client.host if request.client else "?")

    async def read_json(request: Request) -> dict:
        try:
            body = await request.json()
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict):
            raise HTTPException(400, "the request must be a JSON object")
        return body

    def limit(request: Request, what: str, count: int, window: float) -> None:
        if not limiter.allow(f"{what}:{client(request)}", count, window):
            raise HTTPException(429, "too many requests, try again later")

    def current_user(request: Request):
        header = request.headers.get("authorization", "")
        if not header.startswith("Bearer "):
            return None
        found = read_token(config.secret, header[7:].strip())
        if not found:
            return None
        user = repo.user(found[0])
        if user is None or user.get("banned") or user.get("epoch", 0) != found[1]:
            return None
        return user

    def require_user(user=Depends(current_user)):
        if user is None:
            raise HTTPException(401, "sign in first")
        return user

    def is_moderator(user) -> bool:
        return user is not None and (user.get("role") == "moderator" or user["id"] in config.moderators)

    def require_moderator(user=Depends(require_user)):
        if not is_moderator(user):
            raise HTTPException(403, "only moderators can do this")
        return user

    def media_url(folder: str, name: str) -> str:
        return f"{config.public_url}/media/{folder}/{name}" if name else ""

    def profile(user, private: bool = False) -> dict:
        data = {"handle": user["handle"], "displayName": user["display_name"], "bio": user.get("bio", ""),
                "avatar": media_url("avatars", user.get("avatar", "")), "joined": user["created_at"]}
        if private:
            data.update(email=user["email"], moderator=is_moderator(user), emailVerified=verified(user))
        return data

    # Подтверждение почты. Аккаунты до него и сервер без почты — подтверждены.
    def verified(user) -> bool:
        return user.get("email_verified", True) or not config.mail_enabled

    def send_verification(user) -> None:
        token = secrets.token_urlsafe(24)
        repo.update_user(user, verify={"hash": hashlib.sha256(token.encode()).hexdigest(),
                                       "expires": now() + config.verify_days * 86400})
        link = f"{config.public_url}/api/auth/verify?u={user['id']}&t={token}"
        try:
            mail.send(config, user["email"], *mail.verification(config, user, link))
        except mail.MailError as e:
            raise HTTPException(502, f"could not send the confirmation email ({e})")

    def signed_in(user, device: bool = False) -> dict:
        days = config.device_days if device else config.session_days
        return {**profile(user, private=True), "token": make_token(config.secret, user["id"], user.get("epoch", 0), days)}

    async def read_upload(upload: UploadFile, limit_bytes: int, what: str) -> bytes:
        data = await upload.read(limit_bytes + 1)
        if len(data) > limit_bytes:
            raise HTTPException(413, f"{what} is larger than {limit_bytes >> 20} MB")
        if not data:
            raise HTTPException(400, f"{what} is empty")
        return data

    async def check(function, *args):
        try:
            return await to_thread.run_sync(function, *args, limiter=checking)
        except checks.CheckError as e:
            raise HTTPException(400, str(e))

    def version_view(item, v) -> dict:
        return {"id": f"{item['id']}-{v['number']}", "number": v["number"], "status": v["status"],
                "note": v.get("note", ""), "report": v.get("report", {}), "meta": v.get("meta", {}),
                "sha256": v["sha256"], "size": v["size"], "created": v["created_at"],
                "reviewed": v.get("reviewed_at")}

    def item_view(item, viewer=None) -> dict:
        owner = repo.user(item["owner_id"])
        version = repo.approved(item)
        data = {
            "id": item["id"], "kind": item["kind"], "slug": item["slug"], "name": item["name"],
            "summary": item["summary"], "description": item.get("description", ""),
            "homepage": item.get("homepage", ""), "license": item.get("license", ""), "uuid": item.get("uuid", ""),
            "preview": media_url("previews", item.get("preview", "")),
            "author": profile(owner) if owner else None, "updated": item["updated_at"],
        }
        if version is not None:
            data["version"] = {"number": version["number"], "sha256": version["sha256"], "size": version["size"],
                               "meta": version.get("meta", {}), "approved": version.get("reviewed_at"),
                               "download": f"{config.public_url}/api/items/{item['id']}/download"}
        if viewer is not None and (viewer["id"] == item["owner_id"] or is_moderator(viewer)):
            data["draft"] = item.get("draft")
            data["versions"] = [version_view(item, v) for v in sorted(item["versions"], key=lambda v: -v["number"])]
        return data

    def card(entry: dict, kind: str) -> dict:
        return {"id": entry["id"], "kind": kind, "slug": entry["slug"], "name": entry["name"],
                "summary": entry["summary"], "preview": media_url("previews", entry.get("preview", "")),
                "updated": entry["approved"],
                "author": {"handle": entry["handle"], "displayName": entry["display"],
                           "avatar": media_url("avatars", entry.get("avatar", ""))}}

    # Общее

    @app.get("/api/info")
    def info(response: Response):
        response.headers["Cache-Control"] = PUBLIC_CACHE
        return {"disclaimer": DISCLAIMER, "kinds": sorted(KINDS), "shellVersions": sorted(checks.SUPPORTED_SHELL),
                "limits": {"extension": config.max_extension, "theme": config.max_theme, "image": config.max_image}}

    # Аккаунт

    @app.post("/api/auth/register")
    async def register(request: Request):
        limit(request, "register-try", 30, 3600)
        body = await read_json(request)
        email = str(body.get("email", "")).strip().lower()
        password = str(body.get("password", ""))
        handle = str(body.get("handle", "")).strip().lower()
        display = str(body.get("displayName", "")).strip() or handle
        if not EMAIL.fullmatch(email):
            raise HTTPException(400, "enter a valid email")
        if len(password) < 10 or len(password) > 200:
            raise HTTPException(400, "the password must be at least 10 characters")
        if not HANDLE.fullmatch(handle) or handle in RESERVED:
            raise HTTPException(400, "the nickname must be 3–24 Latin letters, digits, _ or -")
        if len(display) > 60:
            raise HTTPException(400, "the name is too long")
        if repo.email_taken(email):
            raise HTTPException(409, "this email is already registered")
        if repo.handle_taken(handle):
            raise HTTPException(409, "this nickname is taken")
        # Не больше пяти новых аккаунтов в час с одного адреса.
        limit(request, "register", 5, 3600)
        user = repo.create_user(email, hash_password(password), handle, display)
        if config.mail_enabled:
            user["email_verified"] = False
            user["lang"] = "ru" if body.get("lang") == "ru" else "en"
            repo.save_user(user)
            try:
                await to_thread.run_sync(send_verification, user)
            except HTTPException:
                pass  # аккаунт есть, письмо можно отправить ещё раз
        return signed_in(user, body.get("device") is True)

    @app.get("/api/auth/verify")
    def verify_email(u: str = Query(""), t: str = Query("")):
        user = repo.user(u)
        pending = (user or {}).get("verify") or {}
        ok = bool(user and pending and pending.get("expires", 0) > now() and
                  hmac.compare_digest(pending.get("hash", ""), hashlib.sha256(t.encode()).hexdigest()))
        if ok:
            repo.update_user(user, email_verified=True, verify=None)
        lang = "ru/" if user and user.get("lang") == "ru" else ""
        return RedirectResponse(f"{config.site_url}/{lang}catalog/#/account?verified={'1' if ok else '0'}", 302)

    @app.post("/api/auth/resend")
    def resend_verification(request: Request, user=Depends(require_user)):
        if verified(user):
            return {"emailVerified": True}
        limit(request, "resend", 3, 3600)
        send_verification(user)
        return {"sent": True}

    @app.post("/api/auth/login")
    async def login(request: Request):
        limit(request, "login", 10, 600)
        body = await read_json(request)
        login_id = str(body.get("login", "")).strip().lower()[:300]
        by_handle = HANDLE.fullmatch(login_id)
        user = repo.user_by_email(login_id) if "@" in login_id else by_handle and repo.user_by_handle(login_id)
        # Подбор пароля к одному аккаунту с разных адресов
        if not limiter.allow(f"login-to:{user['id'] if user else login_id}", 20, 900):
            raise HTTPException(429, "too many requests, try again later")
        # Хеш считается и для несуществующего пользователя — по времени
        # ответа нельзя узнать, есть ли такой адрес.
        stored = user["password"] if user else no_password
        if not check_password(str(body.get("password", "")), stored) or not user:
            raise HTTPException(401, "wrong email, nickname or password")
        if user.get("banned"):
            raise HTTPException(403, "this account is blocked")
        return signed_in(user, body.get("device") is True)

    @app.post("/api/auth/logout")
    def logout(user=Depends(current_user)):
        # Выход везде: старые токены с прежней эпохой больше не действуют.
        if user is not None:
            repo.update_user(user, epoch=user.get("epoch", 0) + 1)
        return {"ok": True}

    @app.get("/api/me")
    def me(user=Depends(current_user)):
        return profile(user, private=True) if user else {"signedIn": False}

    @app.patch("/api/me")
    async def update_me(request: Request, user=Depends(require_user)):
        body = await read_json(request)
        changes = {}
        if "displayName" in body:
            display = str(body["displayName"]).strip()
            if not 1 <= len(display) <= 60:
                raise HTTPException(400, "the name must be 1–60 characters")
            changes["display_name"] = display
        if "bio" in body:
            bio = str(body["bio"]).strip()
            if len(bio) > 500:
                raise HTTPException(400, "the description is longer than 500 characters")
            changes["bio"] = bio
        if "handle" in body:
            handle = str(body["handle"]).strip().lower()
            if not HANDLE.fullmatch(handle) or handle in RESERVED:
                raise HTTPException(400, "the nickname must be 3–24 Latin letters, digits, _ or -")
            if handle != user["handle"] and repo.handle_taken(handle):
                raise HTTPException(409, "this nickname is taken")
            changes["handle"] = handle
        if "password" in body:
            if not check_password(str(body.get("currentPassword", "")), user["password"]):
                raise HTTPException(403, "the current password is wrong")
            password = str(body["password"])
            if len(password) < 10:
                raise HTTPException(400, "the password must be at least 10 characters")
            changes.update(password=hash_password(password), epoch=user.get("epoch", 0) + 1)
        user = repo.update_user(user, **changes)
        return signed_in(user) if "password" in changes else profile(user, private=True)

    @app.post("/api/me/avatar")
    async def upload_avatar(request: Request, file: UploadFile = File(...), user=Depends(require_user)):
        limit(request, "avatar", 20, 3600)
        raw = await read_upload(file, config.max_image, "the photo")
        png = await check(checks.reencode_image, raw, 256, True)
        name = f"{user['id']}-{secrets.token_hex(6)}.png"
        repo.update_user(user, avatar=name)
        store.put(f"media/avatars/{name}", png, "image/png")
        if user.get("avatar"):
            store.delete(f"media/avatars/{user['avatar']}")
        return {"avatar": media_url("avatars", name)}

    @app.delete("/api/me/avatar")
    def delete_avatar(user=Depends(require_user)):
        repo.update_user(user, avatar="")
        if user.get("avatar"):
            store.delete(f"media/avatars/{user['avatar']}")
        return {"avatar": ""}

    @app.get("/api/users/{handle}")
    def user_page(handle: str, response: Response, viewer=Depends(current_user)):
        user = repo.user_by_handle(handle.lower()) if HANDLE.fullmatch(handle.lower()) else None
        if user is None or user.get("banned"):
            raise HTTPException(404, "no such user")
        own = viewer is not None and viewer["id"] == user["id"]
        items = [item_view(i, viewer) for i in repo.items_of(user["id"]) if own or repo.approved(i)]
        items.sort(key=lambda i: -i["updated"])
        if viewer is None:
            response.headers["Cache-Control"] = PUBLIC_CACHE
        return {"user": profile(user), "items": items}

    @app.get("/media/{folder}/{name}")
    def media(folder: str, name: str):
        if folder not in ("avatars", "previews") or not MEDIA_NAME.fullmatch(name):
            raise HTTPException(404, "not found")
        data = store.get(f"media/{folder}/{name}")
        if data is None:
            raise HTTPException(404, "not found")
        # Имя картинки меняется при замене — её можно кэшировать надолго.
        return Response(data, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400, s-maxage=31536000, immutable"})

    # Каталог

    @app.get("/api/items")
    def list_items(response: Response, kind: str = Query("extension"), q: str = Query("", max_length=80),
                   sort: str = Query("new"), page: int = Query(1, ge=1, le=500)):
        if kind not in KINDS:
            raise HTTPException(400, "unknown kind")
        entries = repo.catalog(kind)
        query = q.strip().lower()
        if query:
            entries = [e for e in entries if query in e["name"].lower() or query in e["summary"].lower()
                       or query in e["handle"]]
        if sort == "name":
            entries.sort(key=lambda e: e["name"].lower())
        else:
            entries.sort(key=lambda e: -(e.get("approved") or 0))
        response.headers["Cache-Control"] = PUBLIC_CACHE
        return {"items": [card(e, kind) for e in entries[(page - 1) * 30:page * 30]], "page": page}

    def find_item(kind: str, slug: str):
        item = repo.item_by_slug(kind, slug) if kind in KINDS and re.fullmatch(r"[a-z0-9-]{1,60}", slug) else None
        if item is None:
            raise HTTPException(404, "not found")
        return item

    def may_see(item, viewer) -> bool:
        """Одобренное видят все, пока автор не заблокирован; остальное — автор и модераторы."""
        if viewer is not None and (viewer["id"] == item["owner_id"] or is_moderator(viewer)):
            return True
        owner = repo.user(item["owner_id"])
        return repo.approved(item) is not None and owner is not None and not owner.get("banned")

    def file_response(item, version) -> Response:
        data = store.get(version["file"])
        if data is None:
            raise HTTPException(404, "the file is missing")
        if item["kind"] == "extension":
            filename, media_type = f"{item.get('uuid') or item['slug']}.zip", "application/zip"
        else:
            filename, media_type = f"{item['slug']}.json", "application/json"
        headers = {"Content-Disposition": f'attachment; filename="{filename}"', "X-Checksum-SHA256": version["sha256"]}
        if version["status"] == "approved":
            headers["Cache-Control"] = "public, max-age=300, s-maxage=86400"
        return Response(data, media_type=media_type, headers=headers)

    # Раньше /api/items/{kind}/{slug}: иначе «id/download» принимался бы за
    # вид и имя.
    @app.get("/api/items/{item_id}/download")
    def download(item_id: str, version: int | None = None, viewer=Depends(current_user)):
        item = repo.item(item_id)
        if item is None or not may_see(item, viewer):
            raise HTTPException(404, "not found")
        privileged = viewer is not None and (viewer["id"] == item["owner_id"] or is_moderator(viewer))
        if version is not None and privileged:
            v = next((v for v in item["versions"] if v["number"] == version), None)
        else:
            v = repo.approved(item)
        if v is None:
            raise HTTPException(404, "no approved version yet")
        return file_response(item, v)

    @app.get("/api/items/{kind}/{slug}")
    def item_page(kind: str, slug: str, response: Response, viewer=Depends(current_user)):
        item = find_item(kind, slug)
        if not may_see(item, viewer):
            raise HTTPException(404, "not found")
        data = item_view(item, viewer)
        data["disclaimer"] = DISCLAIMER
        if viewer is None:
            response.headers["Cache-Control"] = PUBLIC_CACHE
        return data

    # Загрузка

    async def check_upload(request, kind: str, owner_id: str, upload, accept_terms) -> tuple:
        if accept_terms not in ("true", "1", "on", "yes"):
            raise HTTPException(400, "you have to accept the terms")
        if not verified(repo.user(owner_id) or {}):
            raise HTTPException(403, "confirm your email first")
        limit(request, "upload", 20, 3600)
        if kind == "extension":
            raw = await read_upload(upload, config.max_extension, "the archive")
            return raw, *await check(checks.check_extension, raw, config.clamav)
        raw = await read_upload(upload, config.max_theme, "the theme file")
        return raw, *await check(checks.check_theme, raw, config.clamav)

    def check_uuid(item, uuid: str) -> None:
        if item.get("uuid") and uuid != item["uuid"]:
            raise HTTPException(400, f"the uuid must stay {item['uuid']}")
        if repo.uuid_owner(uuid) not in (None, item.get("id")):
            raise HTTPException(409, "an extension with this uuid is already published by someone else")

    def add_version(item, raw: bytes, meta: dict, report: dict) -> dict:
        extension = item["kind"] == "extension"
        if extension:
            check_uuid(item, meta["uuid"])
            item["uuid"] = meta["uuid"]
        number = max((v["number"] for v in item["versions"]), default=0) + 1
        path = f"files/{item['id']}/{number}-{secrets.token_hex(6)}{'.zip' if extension else '.json'}"
        store.put(path, raw, "application/zip" if extension else "application/json")
        report["errors"] = report["errors"][:50]
        status = "rejected" if report["errors"] else "pending"
        note = ("Automatic check: " + "; ".join(report["errors"]))[:900] if report["errors"] else ""
        version = {"number": number, "file": path, "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw),
                   "meta": meta, "report": report, "status": status, "note": note, "reviewer": None,
                   "terms_at": now(), "created_at": now(), "reviewed_at": now() if status == "rejected" else None}
        item["versions"].append(version)
        return version

    async def read_preview(upload: UploadFile | None) -> bytes | None:
        if upload is None or not upload.filename:
            return None
        return await check(checks.reencode_image, await read_upload(upload, config.max_image, "the picture"), 1280)

    def put_preview(item: dict, png: bytes) -> str:
        name = f"{item['id']}-{secrets.token_hex(6)}.png"
        store.put(f"media/previews/{name}", png, "image/png")
        return name

    def drop_preview(name: str | None) -> None:
        if name:
            store.delete(f"media/previews/{name}")

    def clean_text(value: str, maximum: int, what: str, required: bool = False) -> str:
        value = (value or "").strip()
        if required and not value:
            raise HTTPException(400, f"{what} is required")
        if len(value) > maximum:
            raise HTTPException(400, f"{what} is longer than {maximum} characters")
        return value

    def clean_url(value: str) -> str:
        value = (value or "").strip()
        if value and not re.match(r"^https://[^\s<>\"']{3,300}$", value):
            raise HTTPException(400, "the homepage must be an https:// address")
        return value

    @app.post("/api/items")
    async def create_item(request: Request, kind: str = Form(...), name: str = Form(...),
                          summary: str = Form(...), description: str = Form(""), homepage: str = Form(""),
                          license: str = Form(""), accept_terms: str = Form(""), file: UploadFile = File(...),
                          preview: UploadFile | None = File(None), user=Depends(require_user)):
        if kind not in KINDS:
            raise HTTPException(400, "unknown kind")
        item = {"kind": kind, "owner_id": user["id"], "name": clean_text(name, 60, "the name", True),
                "summary": clean_text(summary, 140, "the short description", True),
                "description": clean_text(description, 5000, "the description"),
                "license": clean_text(license, 60, "the license"), "homepage": clean_url(homepage),
                "preview": "", "uuid": "", "versions": [], "created_at": now(), "updated_at": now()}
        # Сначала проверить файл и картинку, потом что-то записывать.
        checked = await check_upload(request, kind, user["id"], file, accept_terms)
        picture = await read_preview(preview)
        if kind == "extension":
            check_uuid(item, checked[1]["uuid"])
        base = slugify(item["name"])
        slug, n = base, 2
        while repo.slug_taken(kind, slug):
            slug, n = f"{base}-{n}", n + 1
        item["slug"] = slug
        item = repo.create_item(item)
        version = add_version(item, *checked)
        if picture:
            item["preview"] = put_preview(item, picture)
        repo.save_item(item)
        return {"item": item_view(item, user), "version": {k: v for k, v in version.items() if k != "file"}}

    def own_item(item_id: str, user):
        item = repo.item(item_id)
        if item is None or (item["owner_id"] != user["id"] and not is_moderator(user)):
            raise HTTPException(404, "not found")
        return item

    @app.post("/api/items/{item_id}/versions")
    async def new_version(request: Request, item_id: str, accept_terms: str = Form(""),
                          file: UploadFile = File(...), user=Depends(require_user)):
        item = own_item(item_id, user)
        checked = await check_upload(request, item["kind"], item["owner_id"], file, accept_terms)
        item = own_item(item_id, user)  # пока файл проверялся, работу могли изменить
        version = add_version(item, *checked)
        repo.save_item(item)
        return {k: v for k, v in version.items() if k != "file"}

    @app.patch("/api/items/{item_id}")
    async def edit_item(item_id: str, name: str = Form(None), summary: str = Form(None),
                        description: str = Form(None), homepage: str = Form(None), license: str = Form(None),
                        preview: UploadFile | None = File(None), user=Depends(require_user)):
        changes = {}
        if name is not None:
            changes["name"] = clean_text(name, 60, "the name", True)
        if summary is not None:
            changes["summary"] = clean_text(summary, 140, "the short description", True)
        if description is not None:
            changes["description"] = clean_text(description, 5000, "the description")
        if homepage is not None:
            changes["homepage"] = clean_url(homepage)
        if license is not None:
            changes["license"] = clean_text(license, 60, "the license")
        own_item(item_id, user)
        picture = await read_preview(preview)
        item = own_item(item_id, user)
        if picture:
            changes["preview"] = put_preview(item, picture)
        # Карточку одобренной работы видят все, поэтому её правки тоже ждут модератора.
        if repo.approved(item) and not is_moderator(user):
            draft = item.get("draft") or {}
            if picture:
                drop_preview(draft.get("preview"))
            item["draft"] = {**draft, **changes, "created_at": now()}
        else:
            if picture:
                drop_preview(item.get("preview"))
            item.update(changes)
        repo.save_item(item)
        return item_view(item, user)

    @app.delete("/api/items/{item_id}")
    def delete_item(item_id: str, user=Depends(require_user)):
        repo.delete_item(own_item(item_id, user))
        return {"ok": True}

    @app.get("/api/my/items")
    def my_items(user=Depends(require_user)):
        items = [item_view(i, user) for i in repo.items_of(user["id"])]
        items.sort(key=lambda i: -i["updated"])
        return {"items": items}

    # Модерация

    def draft_view(item, user) -> dict:
        """Карточка с правками автора; что изменилось — в отчёте."""
        draft = {k: v for k, v in item["draft"].items() if k != "created_at"}
        was = [{"file": k, "line": 0, "what": "changed by the author, was", "code": str(item.get(k) or "—")[:200]}
               for k in draft]
        return {**item_view({**item, **draft}, user), "pending": {
            "id": f"{item['id']}-0", "number": 0, "status": "pending", "note": "", "meta": {},
            "report": {"kind": item["kind"], "warnings": was, "errors": [], "files": 0},
            "sha256": "", "size": 0, "created": item["draft"]["created_at"], "reviewed": None}}

    def review_draft(item_id: str, approve: bool) -> dict:
        item = repo.item(item_id)
        draft = (item or {}).pop("draft", None)
        if not draft:
            raise HTTPException(404, "not found")
        draft.pop("created_at")
        if "preview" in draft:
            drop_preview(item.get("preview") if approve else draft["preview"])
        if approve:
            item.update(draft)
        repo.save_item(item)
        return {"status": "approved" if approve else "rejected"}

    @app.get("/api/mod/queue")
    def queue(user=Depends(require_moderator)):
        result = []
        for pending in repo.queue():
            item = repo.item(pending["item"])
            if pending["number"] == 0 and item and item.get("draft"):
                result.append(draft_view(item, user))
                continue
            v = next((v for v in (item or {}).get("versions", []) if v["number"] == pending["number"]), None)
            if v is None or v["status"] != "pending":
                continue
            data = item_view(item, user)
            data["pending"] = version_view(item, v)
            result.append(data)
        return {"queue": result}

    def find_version(version_id: str):
        item_id, _, number = version_id.rpartition("-")
        item = repo.item(item_id)
        v = next((v for v in (item or {}).get("versions", []) if str(v["number"]) == number), None)
        if v is None:
            raise HTTPException(404, "not found")
        return item, v

    @app.post("/api/mod/versions/{version_id}/{decision}")
    async def review(request: Request, version_id: str, decision: str, user=Depends(require_moderator)):
        if decision not in ("approve", "reject"):
            raise HTTPException(404, "not found")
        body = await read_json(request)
        note = str(body.get("note", "")).strip()[:1000]
        if version_id.endswith("-0"):
            return review_draft(version_id[:-2], decision == "approve")
        item, v = find_version(version_id)
        if decision == "reject" and not note:
            raise HTTPException(400, "tell the author why")
        if decision == "approve" and v.get("report", {}).get("errors"):
            raise HTTPException(400, "this version failed the automatic check")
        if decision == "approve" and item["kind"] == "extension":
            check_uuid(item, v["meta"]["uuid"])
        v.update(status="approved" if decision == "approve" else "rejected", note=note, reviewer=user["id"],
                 reviewed_at=now())
        repo.save_item(item)
        return {"status": v["status"]}

    @app.post("/api/mod/users/{handle}/ban")
    async def ban(handle: str, request: Request, user=Depends(require_moderator)):
        body = await read_json(request)
        target = repo.user_by_handle(handle.lower())
        if target is None:
            raise HTTPException(404, "no such user")
        if is_moderator(target):
            raise HTTPException(400, "moderators cannot be blocked here")
        banned = bool(body.get("banned", True))
        repo.ban(target["id"], banned)
        return {"banned": banned}

    # Антивирус из GitHub Actions
    # На Vercel ClamAV не запустить, поэтому его запускает workflow
    # .github/workflows/antivirus.yml по расписанию: берёт версии без
    # проверки, сканирует и присылает итог. Доступ — по ключу
    # HYPEDE_STORE_SCAN_TOKEN (секрет репозитория и переменная Vercel).

    def require_scanner(request: Request) -> None:
        header = request.headers.get("authorization", "")
        if not config.scan_token or not hmac.compare_digest(header, f"Bearer {config.scan_token}"):
            raise HTTPException(403, "scanner only")

    @app.get("/api/scan/queue")
    def scan_queue(request: Request):
        require_scanner(request)
        todo = []
        for pending in repo.queue():
            item = repo.item(pending["item"])
            v = next((v for v in (item or {}).get("versions", []) if v["number"] == pending["number"]), None)
            if v and v.get("report", {}).get("antivirus", "unavailable") == "unavailable":
                todo.append({"id": f"{item['id']}-{v['number']}", "kind": item["kind"], "sha256": v["sha256"]})
        return {"versions": todo}

    @app.get("/api/scan/file/{version_id}")
    def scan_file(version_id: str, request: Request):
        require_scanner(request)
        item, v = find_version(version_id)
        data = store.get(v["file"])
        if data is None:
            raise HTTPException(404, "the file is missing")
        return Response(data, media_type="application/octet-stream")

    @app.post("/api/scan/{version_id}")
    async def scan_result(version_id: str, request: Request):
        require_scanner(request)
        body = await read_json(request)
        result = str(body.get("antivirus", ""))[:300]
        if result != "clean" and not result.startswith("infected"):
            raise HTTPException(400, "antivirus must be clean or infected: …")
        item, v = find_version(version_id)
        v.setdefault("report", {})["antivirus"] = result
        if result.startswith("infected") and v["status"] == "pending":
            v["report"].setdefault("errors", []).append("antivirus: " + result)
            v.update(status="rejected", note=f"Automatic check: antivirus: {result}", reviewed_at=now())
        repo.save_item(item)
        return {"status": v["status"]}

    cloudai.register(app, config, repo, require_user, verified, limiter, read_json)
    return app


def main() -> None:
    import uvicorn
    uvicorn.run(create_app(), host="0.0.0.0", port=8080, proxy_headers=True, forwarded_allow_ips="127.0.0.1")
