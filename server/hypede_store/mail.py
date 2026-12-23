"""Письма через Resend или Cloudflare Email Service (REST API)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request

CLOUDFLARE = "https://api.cloudflare.com/client/v4/accounts/{account}/email/sending/send"
RESEND = "https://api.resend.com/emails"


class MailError(Exception):
    pass


def send(config, to: str, subject: str, text: str, html: str) -> None:
    """Отправить письмо. Без настроек почты — MailError."""
    if not config.mail_enabled:
        raise MailError("mail is not configured")
    body = json.dumps({"from": config.mail_from, "to": [to], "subject": subject, "text": text, "html": html}).encode()
    url, token = (RESEND, config.mail_resend) if config.mail_resend else \
        (CLOUDFLARE.format(account=config.mail_account), config.mail_token)
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "hypede-store"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            reply = json.loads(e.read() or b"{}")
            errors = reply.get("errors") or [reply]
        except ValueError:
            errors = []
        raise MailError("; ".join(str(x.get("message", x)) for x in errors) or f"HTTP {e.code}")
    except (urllib.error.URLError, OSError) as e:
        raise MailError(str(e))
    if not (result.get("success") or result.get("id")):
        raise MailError(str(result.get("errors") or "unknown error"))


def verification(config, user: dict, link: str) -> tuple[str, str, str]:
    """Тема, текст и HTML письма с подтверждением почты (по-русски или по-английски)."""
    ru = user.get("lang") == "ru"
    name = user["handle"]  # в отображаемое имя можно вписать чужую ссылку
    if ru:
        subject = "Подтвердите почту в каталоге HypeDE"
        lines = [f"Здравствуйте, {name}!", "",
                 "Чтобы публиковать расширения и темы на extensions.hypede.xyz, подтвердите почту:", link, "",
                 "Ссылка действует 2 дня. Если вы не регистрировались, просто удалите это письмо."]
        button = "Подтвердить почту"
    else:
        subject = "Confirm your email for the HypeDE catalog"
        lines = [f"Hi {name},", "",
                 "To publish extensions and themes on extensions.hypede.xyz, confirm your email:", link, "",
                 "The link works for 2 days. If you did not sign up, just delete this email."]
        button = "Confirm email"
    text = "\n".join(lines)
    from html import escape
    paragraphs = "".join(f"<p>{escape(line)}</p>" for line in lines if line and line != link)
    html = (f'<div style="font-family:Roboto,Arial,sans-serif;font-size:15px;color:#1f1f1f;max-width:520px">'
            f'<p style="font-size:20px;font-weight:700;color:#6d3df5">HypeDE</p>{paragraphs}'
            f'<p><a href="{escape(link)}" style="display:inline-block;padding:12px 22px;border-radius:999px;'
            f'background:#6d3df5;color:#fff;text-decoration:none;font-weight:600">{escape(button)}</a></p>'
            f'<p style="font-size:12px;color:#666">{escape(link)}</p></div>')
    return subject, text, html
