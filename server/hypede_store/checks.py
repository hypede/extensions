"""Автоматическая проверка загрузок: расширения, темы, картинки.

Автоматика ничего не одобряет сама — она только отсеивает явно плохое
(вирус по ClamAV, исполняемые файлы, испорченный архив) и готовит
модератору отчёт: что в архиве, какие места кода стоит посмотреть. Публичным
расширение или тема становятся только после ручной проверки.

Отчёт: {"antivirus": "clean" | "infected: …" | "unavailable", "files": N,
"warnings": [{"file", "line", "what"}], "errors": [...]}. Если есть errors,
версия отклоняется сразу.
"""

from __future__ import annotations

import base64
import io
import json
import re
import shutil
import subprocess
import tempfile
import zipfile
import zlib
from pathlib import Path, PurePosixPath

from PIL import Image, ImageOps

SUPPORTED_SHELL = {"48", "49", "50", "51"}
UUID = re.compile(r"^[A-Za-z0-9._-]{1,64}@[A-Za-z0-9._-]{1,64}$")
MAX_FILES = 600
MAX_UNPACKED = 40 * 1024 * 1024
MAX_CODE = 4 * 1024 * 1024
MAX_METADATA = 64 * 1024
MAX_WARNINGS = 300
# Обои 5K и фото с телефона проходят, а разбор занимает до 110 МБ памяти. WebP Pillow держит в четырёх копиях.
MAX_PIXELS = 16_000_000
MAX_WEBP_PIXELS = 5_000_000
IMAGE_FORMATS = ("PNG", "JPEG", "WEBP", "GIF")

# Что не должно лежать в расширении GNOME: исполняемые файлы и библиотеки.
BINARY_MAGIC = [b"\x7fELF", b"MZ", b"\xca\xfe\xba\xbe", b"\xcf\xfa\xed\xfe", b"#!/"]
FORBIDDEN_EXT = {".so", ".exe", ".dll", ".bin", ".appimage", ".deb", ".rpm", ".msi", ".dylib", ".bat", ".cmd",
                 ".ps1", ".jar", ".pyc"}
ALLOWED_EXT = {".js", ".mjs", ".json", ".css", ".xml", ".compiled", ".svg", ".png", ".jpg", ".jpeg", ".webp",
               ".gif", ".mo", ".po", ".pot", ".txt", ".md", ".ui", ".ogg", ".oga", ".wav", ".gresource", "",
               ".license", ".html", ".gschema"}

# Места кода, которые модератор должен посмотреть внимательно.
CODE_PATTERNS = [
    (re.compile(r"\b(Gio\.Subprocess|GLib\.spawn\w*|spawn_command_line\w*|Util\.spawn\w*|trySpawn\w*)\b"),
     "runs programs"),
    (re.compile(r"\b(pkexec|sudo|doas)\b"), "asks for administrator rights"),
    (re.compile(r"\b(curl|wget|nc|bash\s+-c|sh\s+-c)\b"), "shell command"),
    (re.compile(r"\b(Soup\.Session|Soup\.Message|fetch\(|XMLHttpRequest|WebSocket)\b"), "network access"),
    (re.compile(r"\beval\s*\(|\bnew\s+Function\s*\("), "runs generated code"),
    (re.compile(r"\b(GLib\.file_set_contents|replace_contents|Gio\.File\.new_for_path\(['\"]/(etc|usr|boot))"),
     "writes files"),
    (re.compile(r"(\.ssh|\.gnupg|Cookies|Login Data|keyring|\.password-store|wallet)", re.I), "touches private data"),
    (re.compile(r"\b(atob|GLib\.base64_decode)\s*\("), "decodes hidden data"),
]
MAX_LINE = 3000  # строка длиннее — похоже на сжатый или запутанный код


class CheckError(ValueError):
    pass


def antivirus(path: Path, scanner: str = "") -> str:
    """«clean», «infected: …» или «unavailable». Без ClamAV ничего не одобряется
    автоматически — версия просто ждёт ручной проверки, как и всегда."""
    scanner = scanner or shutil.which("clamdscan") or shutil.which("clamscan") or ""
    if not scanner:
        return "unavailable"
    argv = [scanner, "--no-summary", "--infected"]
    if Path(scanner).name == "clamscan":
        argv.append("--recursive")
    try:
        result = subprocess.run(argv + [str(path)], capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"
    if result.returncode == 0:
        return "clean"
    if result.returncode == 1:
        found = result.stdout.strip().splitlines()[-1:] or ["threat found"]
        return "infected: " + found[0].split(":", 1)[-1].strip().removesuffix(" FOUND")
    return "unavailable"


# Расширения

def _read(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    """Файл из архива — не больше размера, который заявлен в каталоге архива."""
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise CheckError(f"{info.filename}: unsupported compression, use a regular zip")
    try:
        with archive.open(info) as file:
            return file.read(info.file_size + 1)
    except (zipfile.BadZipFile, zlib.error, EOFError, OSError, RuntimeError) as e:
        raise CheckError(f"{info.filename}: broken archive ({e.__class__.__name__})")


def _code_warnings(name: str, text: str) -> list[dict]:
    lines = text.split("\n")
    found = [{"file": name, "line": number, "what": "very long line (minified or obfuscated code)"}
             for number, line in enumerate(lines, 1) if len(line) > MAX_LINE]
    for pattern, what in CODE_PATTERNS:
        number, start = 1, 0
        for match in pattern.finditer(text):
            number, start = number + text.count("\n", start, match.start()), match.start()
            if len(found) > MAX_WARNINGS:
                break
            warning = {"file": name, "line": number, "what": what, "code": lines[number - 1].strip()[:200]}
            if warning not in found[-1:]:
                found.append(warning)
    return found


def check_extension(raw: bytes, scanner: str = "") -> tuple[dict, dict]:
    """Проверить zip расширения GNOME Shell. Возвращает (metadata, отчёт)."""
    report = {"kind": "extension", "warnings": [], "errors": [], "files": 0}
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise CheckError("this is not a zip archive")
    infos = archive.infolist()
    report["files"] = len(infos)
    if len(infos) > MAX_FILES:
        raise CheckError(f"too many files in the archive (more than {MAX_FILES})")
    if sum(i.file_size for i in infos) > MAX_UNPACKED:
        raise CheckError("the archive unpacks to more than 40 MB")

    names = {}
    for info in infos:
        name = info.filename
        path = PurePosixPath(name)
        if name.startswith("/") or ".." in path.parts or "\\" in name:
            raise CheckError(f"unsafe path in the archive: {name}")
        # Символьные ссылки (атрибуты Unix) в расширении не нужны.
        if (info.external_attr >> 16) & 0o170000 == 0o120000:
            raise CheckError(f"symbolic link in the archive: {name}")
        if info.is_dir():
            continue
        if name in names:
            raise CheckError(f"two files with the same name in the archive: {name}")
        names[name] = info

    # metadata.json — в корне архива (как у gnome-extensions pack).
    if "metadata.json" not in names:
        raise CheckError("metadata.json must be at the root of the archive")
    if "extension.js" not in names:
        raise CheckError("extension.js must be at the root of the archive")
    if names["metadata.json"].file_size > MAX_METADATA:
        raise CheckError("metadata.json is too large")
    metadata = _read(archive, names["metadata.json"])
    try:
        meta = json.loads(metadata.decode("utf-8"))
    except (ValueError, RecursionError) as e:
        raise CheckError(f"metadata.json is not valid JSON ({e})")
    if not isinstance(meta, dict):
        raise CheckError("metadata.json must be an object")
    uuid = str(meta.get("uuid", ""))
    if not UUID.fullmatch(uuid):
        raise CheckError("metadata.json: uuid must look like name@author.example")
    for key in ("name", "description"):
        if not str(meta.get(key, "")).strip():
            raise CheckError(f"metadata.json: no {key}")
    versions = meta.get("shell-version")
    if not isinstance(versions, list) or not all(isinstance(v, str) for v in versions):
        raise CheckError("metadata.json: shell-version must be a list of strings")
    if not {v.split(".")[0] for v in versions} & SUPPORTED_SHELL:
        raise CheckError("metadata.json: shell-version must include a GNOME Shell version HypeDE runs "
                         f"({', '.join(sorted(SUPPORTED_SHELL))})")

    if sum(i.file_size for n, i in names.items() if n.lower().endswith((".js", ".mjs"))) > MAX_CODE:
        raise CheckError("more than 4 MB of code")
    for name, info in names.items():
        suffix = PurePosixPath(name).suffix.lower()
        data = _read(archive, info)
        if suffix in FORBIDDEN_EXT:
            report["errors"].append(f"{name}: executable files are not allowed in extensions")
            continue
        if any(data.startswith(m) for m in BINARY_MAGIC[:4]):
            report["errors"].append(f"{name}: compiled program inside the extension")
            continue
        if data.startswith(b"#!/"):
            report["warnings"].append({"file": name, "line": 1, "what": "script that can be run"})
        if suffix not in ALLOWED_EXT and not name.endswith(".gschema.xml"):
            report["warnings"].append({"file": name, "line": 0, "what": f"unusual file type {suffix or '(none)'}"})
        if suffix in (".js", ".mjs"):
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                report["errors"].append(f"{name}: not a text file")
                continue
            report["warnings"] += _code_warnings(name, text)
    if len(report["warnings"]) > MAX_WARNINGS:
        report["warnings"][MAX_WARNINGS:] = [{"file": "", "line": 0, "what": "more places than shown here, read all the code"}]

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "extension.zip"
        path.write_bytes(raw)
        report["antivirus"] = antivirus(path, scanner)
    if report["antivirus"].startswith("infected"):
        report["errors"].append("antivirus: " + report["antivirus"])

    clean_meta = {k: meta[k] for k in ("uuid", "name", "description", "shell-version", "version", "url",
                                       "settings-schema", "gettext-domain") if k in meta}
    return clean_meta, report


# Темы

# Группы и ключи формата темы HypeDE (apps/theme/hypede_theme.py, TABLE).
THEME_KEYS = {
    "colors": {"scheme", "accent", "gnome-accent", "shelf", "menus"},
    "wallpaper": {"light", "dark", "fit", "color", "live", "live-speed"},
    "shelf": {"position", "alignment", "style", "size", "icon-size", "opacity", "blur", "indicator",
              "hover-zoom", "show-date"},
    "launcher": {"style", "columns", "icon-size", "labels", "opacity", "blur"},
    "desktop": {"icons", "icon-size", "show-home", "show-trash"},
    "windows": {"corner-radius", "rounded-windows", "window-radius", "animations", "animation-speed", "genie",
                "jelly", "buttons", "notifications", "greeting"},
    "lockscreen": {"style", "clock", "clock-color", "clock-size", "message", "wallpaper", "blur", "dim", "waves",
                   "cards"},
    "fonts": {"interface", "documents", "monospace"},
    "icons": {"theme", "cursor", "cursor-size"},
    "sounds": {"theme"},
}
THEME_TOP = {"hypede-theme", "name", "author", "description", "files",
             "sound-files", "icon-files", "shell-css"} | set(THEME_KEYS)
# Пакет темы (формат 2): звуки, значки и CSS оболочки
SOUND_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,60}\.(oga|ogg|wav)$")
ICON_NAME = re.compile(r"^(apps|places|mimetypes|status|devices|actions|categories|emblems)/"
                       r"[A-Za-z0-9][A-Za-z0-9._-]{0,120}\.(svg|png)$")
MAX_CSS = 256 * 1024
MEDIA_MAGIC = {
    ".png": [(0, b"\x89PNG\r\n\x1a\n")], ".jpg": [(0, b"\xff\xd8\xff")], ".jpeg": [(0, b"\xff\xd8\xff")],
    ".gif": [(0, b"GIF87a"), (0, b"GIF89a")], ".webp": [(8, b"WEBP")], ".mp4": [(4, b"ftyp")],
    ".mov": [(4, b"ftyp"), (4, b"moov")], ".webm": [(0, b"\x1a\x45\xdf\xa3")], ".mkv": [(0, b"\x1a\x45\xdf\xa3")],
}


def _check_svg(name: str, raw: bytes) -> None:
    import xml.etree.ElementTree as ET
    text = raw.decode("utf-8", "strict")
    if re.search(r"<!DOCTYPE|<!ENTITY|<\?xml-stylesheet", text, re.I):
        raise CheckError(f"{name}: SVG with DOCTYPE or entities")
    root = ET.fromstring(text)
    if root.tag.rsplit("}", 1)[-1] != "svg":
        raise CheckError(f"{name}: not an SVG")
    bad = {"script", "foreignobject", "iframe", "embed", "object", "audio", "video", "image"}
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1].lower()
        if tag in bad:
            raise CheckError(f"{name}: <{tag}> is not allowed in SVG")
        for k, v in el.attrib.items():
            attr = k.rsplit("}", 1)[-1].lower()
            if attr.startswith("on") or "javascript:" in v.lower():
                raise CheckError(f"{name}: script in SVG")
            if attr == "href" and not v.startswith("#"):
                raise CheckError(f"{name}: external link in SVG")
            if re.search(r"url\(\s*['\"]?(?!#)", v, re.I):
                raise CheckError(f"{name}: external address in SVG")


def check_theme(raw: bytes, scanner: str = "") -> tuple[dict, dict]:
    """Проверить JSON темы HypeDE. Возвращает (сведения, отчёт)."""
    report = {"kind": "theme", "warnings": [], "errors": [], "files": 0}
    try:
        theme = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as e:
        raise CheckError(f"not a JSON theme file ({e})")
    if not isinstance(theme, dict) or theme.get("hypede-theme") not in (1, 2):
        raise CheckError("not a HypeDE theme (\"hypede-theme\": 1 or 2 is missing)")
    if not str(theme.get("name") or "").strip():
        raise CheckError("the theme has no name")
    for key in theme:
        if key not in THEME_TOP:
            report["errors"].append(f"unknown field “{key}”")
    for group, keys in THEME_KEYS.items():
        value = theme.get(group)
        if value is None:
            continue
        if not isinstance(value, dict):
            report["errors"].append(f"{group} must be an object")
            continue
        for key, item in value.items():
            if key not in keys:
                report["errors"].append(f"{group}.{key}: unknown setting")
            elif isinstance(item, (dict, list)):
                report["errors"].append(f"{group}.{key}: must be a simple value")
            elif isinstance(item, str) and item.startswith(("http:", "https:", "ftp:", "smb:", "sftp:")):
                report["errors"].append(f"{group}.{key}: network addresses are not allowed")
    files = theme.get("files") or {}
    if not isinstance(files, dict):
        raise CheckError("files must be an object")
    report["files"] = len(files)
    with tempfile.TemporaryDirectory() as tmp:
        for name, blob in files.items():
            safe = PurePosixPath(str(name)).name
            ext = PurePosixPath(safe).suffix.lower()
            try:
                data = base64.b64decode(blob, validate=True)
            except (ValueError, TypeError):
                report["errors"].append(f"{safe}: broken base64")
                continue
            try:
                if ext == ".svg":
                    _check_svg(safe, data)
                elif ext in MEDIA_MAGIC:
                    if not any(data[o:o + len(s)] == s for o, s in MEDIA_MAGIC[ext]):
                        raise CheckError(f"{safe}: content does not match {ext}")
                    if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                        _open_image(data, safe)
                else:
                    raise CheckError(f"{safe}: such files are not allowed in themes")
            except (CheckError, UnicodeDecodeError, SyntaxError) as e:
                report["errors"].append(str(e))
                continue
            (Path(tmp) / f"{len(list(Path(tmp).iterdir()))}{ext}").write_bytes(data)
        for name, data in _pack_files(theme, report):
            (Path(tmp) / f"{len(list(Path(tmp).iterdir()))}{PurePosixPath(name).suffix}").write_bytes(data)
        report["files"] += sum(len(theme.get(k) or {}) for k in ("sound-files", "icon-files"))
        (Path(tmp) / "theme.json").write_bytes(raw)
        report["antivirus"] = antivirus(Path(tmp), scanner)
    if report["antivirus"].startswith("infected"):
        report["errors"].append("antivirus: " + report["antivirus"])
    info = {"name": str(theme["name"])[:80], "author": str(theme.get("author") or "")[:80],
            "description": str(theme.get("description") or "")[:300],
            "scheme": (theme.get("colors") or {}).get("scheme", "default"),
            "accent": (theme.get("colors") or {}).get("accent", "")}
    return info, report


def _pack_files(theme: dict, report: dict) -> list:
    """Звуки, значки и CSS из пакета темы; ошибки — в отчёт."""
    out = []
    for key, pattern in (("sound-files", SOUND_NAME), ("icon-files", ICON_NAME)):
        files = theme.get(key) or {}
        if not isinstance(files, dict):
            report["errors"].append(f"{key} must be an object")
            continue
        for name, blob in files.items():
            name = str(name)
            if not pattern.fullmatch(name) or ".." in name:
                report["errors"].append(f"{key}: bad file name “{name}”")
                continue
            try:
                data = base64.b64decode(blob, validate=True)
                if key == "sound-files":
                    ogg = data[:4] == b"OggS"
                    wav = data[:4] == b"RIFF" and data[8:12] == b"WAVE"
                    if not (ogg if name.endswith((".oga", ".ogg")) else wav):
                        raise CheckError(f"{name}: not a sound")
                elif name.endswith(".svg"):
                    _check_svg(name, data)
                else:
                    _open_image(data, name)
            except (ValueError, TypeError):
                report["errors"].append(f"{name}: broken base64")
                continue
            except (CheckError, UnicodeDecodeError, SyntaxError) as e:
                report["errors"].append(str(e))
                continue
            out.append((name, data))
    css = theme.get("shell-css")
    if css is not None:
        if not isinstance(css, str) or len(css) > MAX_CSS:
            report["errors"].append("shell-css must be text up to 256 KB")
        elif re.search(r"@import|url\(\s*['\"]?(?!embedded:)", css, re.I):
            report["errors"].append("shell-css: @import and outside url() are not allowed")
    return out


# Картинки

def _open_image(raw: bytes, name: str = "image") -> Image.Image:
    """Формат и размер — по заголовку, пиксели ещё не распакованы."""
    try:
        Image.open(io.BytesIO(raw), formats=IMAGE_FORMATS).verify()
        image = Image.open(io.BytesIO(raw), formats=IMAGE_FORMATS)
    except Exception as e:  # на испорченных файлах Pillow бросает что угодно
        raise CheckError(f"{name}: not a valid image ({e.__class__.__name__})")
    if image.width * image.height > MAX_PIXELS:
        raise CheckError(f"{name}: the image is too large")
    return image


def reencode_image(raw: bytes, max_side: int, square: bool = False) -> bytes:
    """Пересобрать картинку в PNG: из файла остаются только пиксели —
    метаданные и всё, что могло прятаться в файле, пропадают."""
    image = _open_image(raw)
    if image.format == "WEBP" and image.width * image.height > MAX_WEBP_PIXELS:
        raise CheckError("the WebP picture is larger than 5 megapixels, use PNG or JPEG")
    out = io.BytesIO()
    try:
        # Прозрачные картинки Pillow при уменьшении копирует целиком: сначала убрать лишние пиксели
        if image.mode != "RGB":
            image.thumbnail((2560, 2560), Image.Resampling.NEAREST)
            image = image.convert("RGBA")
        if square:
            side = min(max_side, *image.size)
            image = ImageOps.fit(image, (side, side), Image.Resampling.LANCZOS)
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        image.convert("RGBA").save(out, "PNG", optimize=True)
    except Exception as e:
        raise CheckError(f"not a valid image ({e.__class__.__name__})")
    return out.getvalue()
