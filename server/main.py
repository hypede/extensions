"""Запуск API каталога на хостинге без Docker (bot-hosting.net и похожих).

Порт — из SERVER_PORT или PORT, иначе 8080. Данные — на диске в
HYPEDE_STORE_DATA (по умолчанию ./data рядом с этим файлом). Антивирус
на таком хостинге не помещается в память: загрузки проверяет
.github/workflows/antivirus.yml через HYPEDE_STORE_SCAN_TOKEN.
"""

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
os.environ.setdefault("HYPEDE_STORE_DATA", str(HERE / "data"))

import uvicorn  # noqa: E402

port = int(os.environ.get("SERVER_PORT") or os.environ.get("PORT") or 8080)
# Адресу из X-Forwarded-For верим, только если запрос пришёл от прокси хостинга, а не напрямую в порт
proxies = os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16")
uvicorn.run("index:app", host="0.0.0.0", port=port, proxy_headers=True, forwarded_allow_ips=proxies,
            app_dir=str(HERE), workers=1)
