"""Настройки сервиса — из переменных окружения.

HYPEDE_STORE_DATA        каталог данных: база, файлы, картинки (./data)
HYPEDE_STORE_ORIGINS     адреса сайта, которым можно ходить в API с входом
                         (через запятую; https://extensions.hypede.xyz)
HYPEDE_STORE_MODERATORS  id аккаунтов модераторов (через запятую); ник и почту может занять кто угодно
HYPEDE_STORE_SECURE      1 — куки только по HTTPS (по умолчанию 1)
HYPEDE_STORE_PUBLIC_URL  внешний адрес API, для ссылок (https://api.extensions.hypede.xyz)
HYPEDE_STORE_CLAMAV      путь к clamdscan или clamscan; пусто — найти самому
HYPEDE_STORE_SECRET      ключ подписи токенов входа (обязателен в бою)
HYPEDE_STORE_SCAN_TOKEN  ключ для проверки антивирусом из GitHub Actions
BLOB_READ_WRITE_TOKEN    задан — данные хранятся в Vercel Blob, а не на диске
HYPEDE_MAIL_RESEND_TOKEN ключ Resend для писем; если задан, письма идут через Resend
HYPEDE_MAIL_CF_ACCOUNT   ID аккаунта Cloudflare для писем (Email Service), если нет ключа Resend
HYPEDE_MAIL_CF_TOKEN     токен Cloudflare с правом Email Sending; без него почта не подтверждается
HYPEDE_MAIL_FROM         отправитель (HypeDE <no-reply@hypede.xyz>; для Cloudflare — no-reply@register.hypede.xyz)
HYPEDE_STORE_SITE        адрес сайта каталога, куда ведёт ссылка из письма
NVIDIA_API_KEY           ключ NVIDIA NIM для облачного помощника; без него /api/ai/chat отвечает 503
HYPEDE_AI_URL            адрес API, совместимого с OpenAI (https://integrate.api.nvidia.com/v1)
HYPEDE_AI_MODEL          модель (deepseek-ai/deepseek-v4-flash)
HYPEDE_AI_<ЛИМИТ>        лимиты помощника, например HYPEDE_AI_MESSAGES_PER_DAY=50 (см. AI_LIMITS)
"""

from __future__ import annotations

import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path


AI_LIMITS = {"messagesPerDay": 50, "messagesPerMinute": 6, "inputChars": 4000, "inputCharsPerDay": 300000,
             "contextChars": 24000, "outputTokens": 1500, "outputTokensPerDay": 60000, "history": 20,
             "serverMessagesPerDay": 1000}


def _ai_limits() -> dict:
    return {k: int(os.environ.get("HYPEDE_AI_" + re.sub(r"([A-Z])", r"_\1", k).upper(), v))
            for k, v in AI_LIMITS.items()}


def _list(name: str, default: str = "") -> list[str]:
    return [p.strip() for p in os.environ.get(name, default).split(",") if p.strip()]


@dataclass
class Config:
    data: Path = field(default_factory=lambda: Path(os.environ.get("HYPEDE_STORE_DATA", "data")).resolve())
    origins: list[str] = field(default_factory=lambda: _list(
        "HYPEDE_STORE_ORIGINS", "https://extensions.hypede.xyz,http://localhost:8000,http://127.0.0.1:8000"))
    moderators: list[str] = field(default_factory=lambda: [m.lower() for m in _list("HYPEDE_STORE_MODERATORS")])
    secure_cookies: bool = field(default_factory=lambda: os.environ.get("HYPEDE_STORE_SECURE", "1") != "0")
    public_url: str = field(default_factory=lambda: os.environ.get(
        "HYPEDE_STORE_PUBLIC_URL", "https://api.extensions.hypede.xyz").rstrip("/"))
    clamav: str = field(default_factory=lambda: os.environ.get("HYPEDE_STORE_CLAMAV", ""))
    # Без ключа в окружении — случайный: входы сбросятся при перезапуске.
    secret: str = field(default_factory=lambda: os.environ.get("HYPEDE_STORE_SECRET") or secrets.token_hex(32))
    scan_token: str = field(default_factory=lambda: os.environ.get("HYPEDE_STORE_SCAN_TOKEN", ""))
    mail_resend: str = field(default_factory=lambda: os.environ.get("HYPEDE_MAIL_RESEND_TOKEN", ""))
    mail_account: str = field(default_factory=lambda: os.environ.get("HYPEDE_MAIL_CF_ACCOUNT", ""))
    mail_token: str = field(default_factory=lambda: os.environ.get("HYPEDE_MAIL_CF_TOKEN", ""))
    mail_from: str = field(default_factory=lambda: os.environ.get("HYPEDE_MAIL_FROM", "HypeDE <no-reply@hypede.xyz>"))
    site_url: str = field(default_factory=lambda: os.environ.get(
        "HYPEDE_STORE_SITE", "https://extensions.hypede.xyz").rstrip("/"))
    ai_key: str = field(default_factory=lambda: os.environ.get("NVIDIA_API_KEY", ""))
    ai_url: str = field(default_factory=lambda: os.environ.get(
        "HYPEDE_AI_URL", "https://integrate.api.nvidia.com/v1").rstrip("/"))
    ai_model: str = field(default_factory=lambda: os.environ.get("HYPEDE_AI_MODEL", "deepseek-ai/deepseek-v4-flash"))
    ai_limits: dict = field(default_factory=_ai_limits)

    # Пределы. На Vercel запрос и ответ функции — не больше 4,5 МБ, поэтому
    # файлы — до 4 МБ (расширениям хватает с запасом; темам — с обоями JPEG).
    max_extension: int = 4 * 1024 * 1024
    max_theme: int = 4 * 1024 * 1024
    max_image: int = 4 * 1024 * 1024
    session_days: int = 30
    device_days: int = 365
    verify_days: int = 2

    @property
    def mail_enabled(self) -> bool:
        return bool(self.mail_resend or (self.mail_account and self.mail_token))
