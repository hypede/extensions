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
uvicorn.run("index:app", host="0.0.0.0", port=port, proxy_headers=True, forwarded_allow_ips="*",
            app_dir=str(HERE), workers=1)
