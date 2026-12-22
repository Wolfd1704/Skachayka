"""Скачивание видео и аудио с YouTube.

Окно на tkinter в тёмной теме, загрузка через yt-dlp, конвертация через ffmpeg.
Запуск: run.bat (или .venv\\Scripts\\python.exe youtube_downloader.py).
"""
from __future__ import annotations

import functools
import html
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
import time
import traceback
import tkinter as tk
import urllib.error
import urllib.request
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from urllib.parse import parse_qs, quote, urlparse

# В сборке PyInstaller (--onefile) __file__ лежит во временной папке, а sys.executable —
# это сам .exe, поэтому настройки, архив, лог и движок кладём рядом с .exe.
FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = (Path(sys.executable) if FROZEN else Path(__file__)).resolve().parent
DEFAULT_DIR = APP_DIR / "downloads"
SETTINGS_PATH = APP_DIR / "settings.json"
ARCHIVE_PATH = APP_DIR / "archive.json"
QUEUE_PATH = APP_DIR / "queue.json"
LOG_PATH = APP_DIR / "run.log"
LOG_LIMIT = 1_000_000
ENGINE_DIR = APP_DIR / "engine"
PYPI_JSON = "https://pypi.org/pypi/yt-dlp/json"

ENGINE_USED = False
ENGINE_ERROR = ""
_ENGINE_HANDLE: object = None


def _use_engine() -> None:
    """Подключить yt-dlp из папки engine рядом с программой (обновлённый движок)."""
    global ENGINE_USED, _ENGINE_HANDLE
    if not (ENGINE_DIR / "yt_dlp" / "__init__.py").is_file():
        return
    if FROZEN:
        # Встроенный yt-dlp ищется раньше sys.path, поэтому ставим свой finder.
        import importlib.abc
        import importlib.machinery

        class EngineFinder(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname != "yt_dlp" and not fullname.startswith("yt_dlp."):
                    return None
                search = path if path is not None else [str(ENGINE_DIR)]
                return importlib.machinery.PathFinder.find_spec(fullname, search)

        _ENGINE_HANDLE = EngineFinder()
        sys.meta_path.insert(0, _ENGINE_HANDLE)
    else:
        sys.path.insert(0, str(ENGINE_DIR))
        _ENGINE_HANDLE = str(ENGINE_DIR)
    ENGINE_USED = True


def _drop_engine() -> None:
    """Откат на встроенный yt-dlp, если движок из engine не импортируется."""
    global ENGINE_USED, _ENGINE_HANDLE
    ENGINE_USED = False
    if isinstance(_ENGINE_HANDLE, str):
        if _ENGINE_HANDLE in sys.path:
            sys.path.remove(_ENGINE_HANDLE)
    elif _ENGINE_HANDLE is not None and _ENGINE_HANDLE in sys.meta_path:
        sys.meta_path.remove(_ENGINE_HANDLE)
    _ENGINE_HANDLE = None
    for name in [n for n in list(sys.modules) if n == "yt_dlp" or n.startswith("yt_dlp.")]:
        del sys.modules[name]


try:
    _use_engine()
    import yt_dlp
    from yt_dlp.utils import DownloadCancelled
except Exception as _engine_exc:  # noqa: BLE001 — сломанный движок не должен ронять программу
    ENGINE_ERROR = f"{type(_engine_exc).__name__}: {_engine_exc}"
    _drop_engine()
    import yt_dlp
    from yt_dlp.utils import DownloadCancelled

VIDEO_QUALITIES = [
    "Лучшее",
    "2160p (4K)",
    "1440p",
    "1080p",
    "720p",
    "480p",
    "360p",
    "240p",
    "144p",
]
AUDIO_FORMATS = ["MP3", "M4A", "OPUS", "WAV", "FLAC"]
AUDIO_BITRATES = ["320 kbps", "256 kbps", "192 kbps", "128 kbps", "96 kbps"]
LOSSLESS_FORMATS = {"wav", "flac"}
LOSSLESS_LABEL = "без потерь"
SUBTITLE_LANGS = {
    "Не сохранять": "",
    "Русский (ru)": "ru",
    "English (en)": "en",
    "Українська (uk)": "uk",
    "Deutsch (de)": "de",
    "Español (es)": "es",
    "Français (fr)": "fr",
}

TRANSLATE_URL = (
    "https://translate.googleapis.com/translate_a/single"
    "?client=gtx&sl=auto&tl=ru&dt=t&q="  # sl=auto: в фолбэке бывает и не английский
)
TRANSLATE_SEPARATOR = "\n@@@\n"  # gtx сохраняет переводы строк, по ним режем батч
MYMEMORY_URL = "https://api.mymemory.translated.net/get?q={}&langpair={}"
MYMEMORY_MAX_BYTES = 500  # предел одного запроса q в байтах UTF-8
TRANSLATE_BATCH_CHARS = 1500
TRANSLATE_BATCH_CUES = 25
TRANSLATE_PAUSE = 0.4  # пауза между запросами, чтобы не ловить 429

COOKIE_BROWSERS = {
    "Не использовать": "",
    "Chrome": "chrome",
    "Edge": "edge",
    "Firefox": "firefox",
}

# --- тёмная палитра ---
BG = "#1b1c21"
PANEL = "#24262e"
FIELD_OFF = "#1f2027"
BORDER = "#343741"
FG = "#e7e9ee"
MUTED = "#9aa0ae"
DISABLED_FG = "#5d616d"
BTN = "#2b2e38"
BTN_HOVER = "#3a3e4b"
BTN_PRESSED = "#22242b"
ACCENT = "#e5484d"
ACCENT_HOVER = "#ff5c60"
ACCENT_PRESSED = "#c23b3f"
LOG_BG = "#14151a"
LOG_FG = "#c9cdd8"
OK_FG = "#4cc38a"
ACCENT_OFF = "#4a2b2d"
ACCENT_OFF_FG = "#b28d8f"


def find_ffmpeg() -> str | None:
    """Путь к ffmpeg: сначала из PATH, потом встроенный в пакет imageio-ffmpeg."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
    except ImportError:
        return None
    try:
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def human_size(num: float | None) -> str:
    if not num:
        return "?"
    for unit in ("Б", "КБ", "МБ"):
        if num < 1024:
            return f"{num:.0f} {unit}" if unit == "Б" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} ГБ"


def human_time(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    seconds = int(seconds)
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def load_settings() -> dict:
    """Сохранённые настройки из settings.json; нет файла или он битый — пусто."""
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load_archive() -> dict:
    """Архив готовых файлов: «id|обрезка|папка» → путь к файлу."""
    try:
        data = json.loads(ARCHIVE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_archive(archive: dict) -> None:
    """Сохранить архив атомарно; ошибка записи не должна ломать загрузку."""
    try:
        tmp = ARCHIVE_PATH.with_name(ARCHIVE_PATH.name + ".tmp")
        tmp.write_text(
            json.dumps(archive, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        tmp.replace(ARCHIVE_PATH)
    except OSError:
        pass


def _queue_urls(value: object) -> list[str]:
    """Список ссылок из файла состояния: только непустые строки."""
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def load_queue() -> dict:
    """Очередь и ошибки прошлого запуска: {"pending": [...], "failed": [...]}."""
    try:
        data = json.loads(QUEUE_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"pending": [], "failed": []}
    if not isinstance(data, dict):
        return {"pending": [], "failed": []}
    return {
        "pending": _queue_urls(data.get("pending")),
        "failed": _queue_urls(data.get("failed")),
    }


def save_queue(pending: list[str], failed: list[str]) -> None:
    """Сохранить очередь и ошибки; оба списка пусты — файл удаляется."""
    try:
        if pending or failed:
            data = {"pending": pending, "failed": failed}
            tmp = QUEUE_PATH.with_name(QUEUE_PATH.name + ".tmp")
            tmp.write_text(
                json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            tmp.replace(QUEUE_PATH)
        elif QUEUE_PATH.exists():
            QUEUE_PATH.unlink()
    except OSError:
        pass


def archive_trim(settings: dict) -> str:
    """Метка обрезки для архива: пусто — без обрезки."""
    start, end = settings["trim"]
    return trim_label(start, end) if (start or end) else ""


def log_line(text: str) -> None:
    """Дописать событие в run.log рядом с программой (с ротацией по размеру)."""
    text = (text or "").strip()
    if not text:
        return
    try:
        if LOG_PATH.is_file() and LOG_PATH.stat().st_size > LOG_LIMIT:
            LOG_PATH.replace(LOG_PATH.with_name(LOG_PATH.name + ".1"))
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with LOG_PATH.open("a", encoding="utf-8") as handle:
            handle.write(f"{stamp}  {text}\n")
    except OSError:
        pass


def expected_suffixes(settings: dict) -> set[str]:
    """Расширения файла, которые даёт текущий режим (проверка записи архива)."""
    if settings["mode"] == "audio":
        return {f".{(settings['audio_format'] or 'mp3').lower()}"}
    return {".mp4", ".mkv", ".webm"}


def fetch_pypi_info() -> dict:
    """Данные о последнем yt-dlp на PyPI (версия и файлы)."""
    import urllib.request

    with urllib.request.urlopen(PYPI_JSON, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_latest_version() -> str:
    """Последняя версия yt-dlp на PyPI без скачивания пакета."""
    return str(fetch_pypi_info()["info"]["version"])


def version_tuple(text: str) -> tuple[int, ...]:
    """Сравнимый вид версии: только числовые части через точку."""
    parts: list[int] = []
    for chunk in (text or "").split("."):
        digits = re.match(r"\d+", chunk)
        if not digits:
            break
        parts.append(int(digits.group()))
    return tuple(parts)


def build_stamp() -> str:
    """Дата сборки .exe или последней правки исходника."""
    target = Path(sys.executable) if FROZEN else Path(__file__)
    try:
        return time.strftime("%d.%m.%Y", time.localtime(target.stat().st_mtime))
    except OSError:
        return "?"


def install_engine(engine_dir: Path, progress=log_line) -> str:
    """Скачать свежий yt-dlp с PyPI в папку engine; возвращает версию."""
    import tempfile
    import zipfile

    progress("движок: узнаю последнюю версию на PyPI")
    info = fetch_pypi_info()
    version = str(info["info"]["version"])
    wheel = next(
        (f for f in info.get("urls") or [] if str(f.get("filename", "")).endswith(".whl")),
        None,
    )
    if not wheel:
        raise RuntimeError("на PyPI не нашёлся wheel-пакет yt-dlp")

    progress(f"движок: качаю yt-dlp {version}")
    engine_dir.mkdir(parents=True, exist_ok=True)
    import urllib.request

    with tempfile.TemporaryDirectory() as tmp:
        archive = Path(tmp) / str(wheel["filename"])
        with urllib.request.urlopen(str(wheel["url"]), timeout=180) as response:
            archive.write_bytes(response.read())
        with zipfile.ZipFile(archive) as bundle:
            members = [name for name in bundle.namelist() if name.startswith("yt_dlp/")]
            if not members:
                raise RuntimeError("в архиве нет пакета yt_dlp")
            target = engine_dir / "yt_dlp"
            if target.is_dir():
                shutil.rmtree(target)
            bundle.extractall(engine_dir, members=members)

    if not (engine_dir / "yt_dlp" / "__init__.py").is_file():
        raise RuntimeError("пакет yt_dlp распаковался не полностью")
    progress(f"движок: yt-dlp {version} распакован в {engine_dir}")
    return version


def archive_profile(settings: dict) -> str:
    """Метка режима и качества для ключа архива.

    Видео: video-<высота> или video-best; аудио: audio-<формат> или
    audio-<формат>-<битрейт> (у форматов без потерь битрейта нет).
    """
    if settings.get("mode") == "audio":
        codec = (settings.get("audio_format") or "mp3").lower()
        bitrate = str(settings.get("audio_bitrate") or "").split()
        return f"audio-{codec}-{bitrate[0]}" if bitrate else f"audio-{codec}"
    height = video_height(str(settings.get("video_quality") or ""))
    return f"video-{height}" if height else "video-best"


def archive_key(url: str, settings: dict, out_dir: Path) -> str | None:
    """Ключ архива: ролик + режим/качество + обрезка + папка; None — нет id."""
    video_id = video_url(url)
    if not video_id:
        return None
    try:
        directory = out_dir.resolve()
    except OSError:
        directory = out_dir
    return (
        f"{video_id}|{archive_profile(settings)}|{archive_trim(settings)}|{directory}"
    )


SHORT_ERRORS = (
    ("winerror 10054", "соединение разорвано"),
    ("timed out", "таймаут соединения"),
    ("private video", "приватное видео"),
    ("members-only", "только для участников канала"),
    ("confirm your age", "нужно подтвердить возраст в аккаунте"),
    ("sign in to confirm", "YouTube просит подтвердить вход — войдите в браузере"),
    ("removed by the uploader", "видео удалено автором"),
    ("video unavailable", "видео недоступно"),
    ("http error 403", "доступ запрещён (HTTP 403)"),
    ("http error 404", "не найдено (HTTP 404)"),
    ("unable to download", "не удалось подключиться к YouTube"),
    ("could not copy", "браузер занят — закройте его и повторите"),
    (
        "failed to decrypt",
        "браузер не отдаёт cookies (шифрование) — попробуйте Firefox",
    ),
    ("cookies database", "в браузере нет cookies YouTube — войдите в него"),
    (
        "netscape",
        "файл cookies в неверном формате — нужен cookies.txt (Netscape)",
    ),
)


def short_error(message: str) -> str:
    """Одна короткая причина сбоя вместо многострочного текста yt-dlp."""
    text = (message or "").strip()
    if not text:
        return "неизвестная ошибка"
    line = text.splitlines()[0].strip()
    line = re.sub(r"^ERROR:\s*", "", line)
    line = re.sub(r"^\[[^\]]*\]\s*", "", line)
    line = re.sub(r"^[\w-]{6,}:\s+", "", line)
    low = line.lower()
    for marker, short in SHORT_ERRORS:
        if marker in low:
            return short
    return line[:160] + ("…" if len(line) > 160 else "") or "неизвестная ошибка"


def format_attempts(mode: str, video_quality: str) -> list[str]:
    """Селекторы формата по порядку: основной, затем запасные на случай HTTP 403."""
    if mode == "audio":
        return ["ba/b", "ba[ext=m4a]/ba[ext=mp4]/b", "b"]
    height = video_height(video_quality)
    if height:
        main = f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]"
        other = f"bv*[height<={height}]+ba/b[height<={height}]/b"
        return [f"{main}/{other}", other, f"b[height<={height}]/b"]
    return ["bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b", "bv*+ba/b", "b"]


def should_retry_format(message: str) -> bool:
    """Сбой потока (HTTP 403) или нет выбранного формата — повторить с запасным."""
    low = (message or "").lower()
    return (
        "http error 403" in low
        or "403: forbidden" in low
        or "requested format is not available" in low
    )


def saved_choice(saved: dict, key: str, choices: list[str], default: str) -> str:
    """Значение из файла, если оно есть в списке; иначе значение по умолчанию."""
    value = saved.get(key)
    return value if value in choices else default


def video_height(label: str) -> int | None:
    """«1080p» -> 1080, «2160p (4K)» -> 2160, «Лучшее» -> None."""
    head = (label or "").split("p")[0]
    return int(head) if head.isdigit() else None


def quality_label(height: int | None, labels: list[str]) -> str:
    """Подпись качества для высоты (None — «Лучшее»), иначе первая подходящая."""
    for label in labels:
        if video_height(label) == height:
            return label
    return labels[0]


def parse_timecode(value: str) -> int | None:
    """«01:23:45» -> секунды; пусто — None. ValueError, если формат неверный."""
    text = (value or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if (
        len(parts) != 3
        or not parts[0].isdigit()
        or len(parts[1]) != 2
        or len(parts[2]) != 2
        or not parts[1].isdigit()
        or not parts[2].isdigit()
    ):
        raise ValueError("Тайминг в формате ЧЧ:ММ:СС, например 00:01:30.")
    hours, minutes, seconds = int(parts[0]), int(parts[1]), int(parts[2])
    if minutes > 59 or seconds > 59:
        raise ValueError("Минуты и секунды — от 00 до 59.")
    return hours * 3600 + minutes * 60 + seconds


def format_timecode(seconds: int) -> str:
    """Секунды -> «01:23:45»."""
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def timecode_name(seconds: int) -> str:
    """Секунды -> «01-23-45» для имени файла (двоеточия в именах запрещены)."""
    return format_timecode(seconds).replace(":", "-")


def trim_label(start: int | None, end: int | None) -> str:
    """«00-00-02 - 00-00-05» — суффикс имени обрезанного файла."""
    return f"{timecode_name(start or 0)} - {timecode_name(end) if end else 'конец'}"


def saved_timecode(saved: dict, key: str) -> str:
    """Сохранённый тайминг, если он корректен; иначе пустая строка."""
    value = saved.get(key)
    if not isinstance(value, str):
        return ""
    try:
        parse_timecode(value)
    except ValueError:
        return ""
    return value.strip()


def parse_playlist_number(value: str, label: str) -> int | None:
    """Номер ролика в плейлисте: пусто — None, иначе целое от 1."""
    text = (value or "").strip()
    if not text:
        return None
    if not text.isdigit() or int(text) < 1:
        raise ValueError(f"Номер «{label}» — целое число от 1, например 10.")
    return int(text)


def saved_playlist_number(saved: dict, key: str) -> str:
    """Сохранённый номер диапазона плейлиста, если он корректен; иначе пусто."""
    value = saved.get(key)
    if not isinstance(value, str):
        return ""
    text = value.strip()
    return text if text.isdigit() and int(text) >= 1 else ""


def playlist_slice(
    total: int, start: int | None, end: int | None
) -> tuple[int, int]:
    """Границы диапазона роликов плейлиста (с 1, конец включительно).

    Пустое начало — с первого ролика, пустой конец — до последнего;
    конец больше total обрезается; first > last — диапазон пуст.
    """
    first = 1 if start is None else start
    last = total if end is None else min(end, total)
    return first, last


def srt_seconds(value: str) -> float:
    """«00:00:03,120», «00:00:03.120» или «00:03.120» -> секунды."""
    text = value.strip().replace(",", ".").split(" ")[0]
    parts = text.split(":")
    try:
        numbers = [float(part) for part in parts]
    except ValueError as exc:
        raise ValueError(value) from exc
    if len(numbers) == 2:
        return numbers[0] * 60 + numbers[1]
    if len(numbers) == 3:
        return numbers[0] * 3600 + numbers[1] * 60 + numbers[2]
    raise ValueError(value)


def parse_srt(text: str) -> list[tuple[float, float, str]]:
    """Разобрать .srt или .vtt в список (начало, конец, текст без разметки)."""
    cues: list[tuple[float, float, str]] = []
    for block in (text or "").replace("\r\n", "\n").split("\n\n"):
        lines = block.splitlines()
        timing = next((i for i, line in enumerate(lines) if "-->" in line), None)
        if timing is None:
            continue
        left, _, right = lines[timing].partition("-->")
        try:
            start, end = srt_seconds(left), srt_seconds(right)
        except ValueError:
            continue
        body = " ".join(" ".join(lines[timing + 1 :]).split())
        body = html.unescape(re.sub(r"<[^>]+>", "", body))
        if body and (not cues or cues[-1][2] != body):
            cues.append((start, end, body))
    return cues


def srt_time(seconds: float) -> str:
    """Секунды -> «01:23:45,678»."""
    milliseconds = max(0, int(round(seconds * 1000)))
    hours, rest = divmod(milliseconds, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, millis = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def write_subtitles(
    cues: list[tuple[float, float, str]], srt_path: Path, txt_path: Path
) -> None:
    """Записать .srt с таймкодами и .txt «[ЧЧ:ММ:СС] текст»."""
    blocks = [
        f"{index}\n{srt_time(start)} --> {srt_time(end)}\n{body}\n"
        for index, (start, end, body) in enumerate(cues, 1)
    ]
    srt_path.write_text("\n".join(blocks), encoding="utf-8")
    lines = [f"[{format_timecode(int(start))}] {body}" for start, _end, body in cues]
    txt_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _translate_request(text: str) -> str:
    """Один запрос к бесплатному Google (gtx)."""
    request = urllib.request.Request(
        TRANSLATE_URL + quote(text), headers={"User-Agent": "Mozilla/5.0"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        data = json.loads(response.read().decode("utf-8", "replace"))
    return "".join(part[0] for part in data[0] if part and part[0])


def translate_text(text: str) -> str:
    """Перевести текст на русский; при сбое — одна повторная попытка."""
    try:
        return _translate_request(text)
    except Exception:  # сеть и ответы сервиса — не повод валить загрузку
        time.sleep(TRANSLATE_PAUSE * 2)
        return _translate_request(text)


def split_mymemory_text(text: str, limit: int = MYMEMORY_MAX_BYTES) -> list[str]:
    """Разбить текст на куски не больше limit байт UTF-8: по словам, если можно."""
    rest = (text or "").strip()
    pieces: list[str] = []
    while rest:
        if len(rest.encode("utf-8")) <= limit:
            pieces.append(rest)
            break
        cut = len(rest)
        while cut > 1 and len(rest[:cut].encode("utf-8")) > limit:
            cut -= 1
        space = rest.rfind(" ", 0, cut + 1)
        if space > 0:
            cut = space
        piece = rest[:cut].strip()
        if piece:
            pieces.append(piece)
        rest = rest[cut:].lstrip()
    return pieces


def parse_mymemory_response(data: dict) -> str:
    """Разобрать ответ MyMemory: перевод, ошибка или исчерпанный лимит."""
    translated = (data.get("responseData") or {}).get("translatedText") or ""
    details = str(data.get("responseDetails") or "")
    upper = f"{translated} {details}".upper()
    if (
        data.get("quotaFinished")
        or "MYMEMORY WARNING" in upper
        or "USED ALL AVAILABLE FREE" in upper
    ):
        raise RuntimeError("дневной лимит исчерпан")
    if str(data.get("responseStatus")) != "200":
        raise RuntimeError(details or "сервис отказал")
    translated = html.unescape(str(translated)).strip()
    if not translated:
        raise RuntimeError("пустой ответ")
    return translated


def translate_text_mymemory(text: str, source: str) -> str:
    """Запасной перевод через MyMemory: без ключа 5000 знаков в день, q ≤ 500 байт."""
    langpair = quote(f"{source.split('-')[0] or 'en'}|ru")
    translated_parts: list[str] = []
    for piece in split_mymemory_text(text):
        if translated_parts:
            time.sleep(TRANSLATE_PAUSE)
        request = urllib.request.Request(
            MYMEMORY_URL.format(quote(piece), langpair),
            headers={"User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            data = json.loads(response.read().decode("utf-8", "replace"))
        translated_parts.append(parse_mymemory_response(data))
    return " ".join(translated_parts)


def translate_error_reason(exc: Exception) -> str:
    """Короткая причина сбоя перевода для журнала."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, urllib.error.URLError):
        return "нет связи с сервисом"
    if isinstance(exc, RuntimeError) and str(exc):
        return str(exc)  # например, «Google: HTTP 429; MyMemory: …»
    return type(exc).__name__


def subtitle_chunks(
    cues: list[tuple[float, float, str]],
) -> list[list[tuple[float, float, str]]]:
    """Разбить реплики на пачки по длине и количеству для одного запроса."""
    chunks: list[list[tuple[float, float, str]]] = []
    chunk: list[tuple[float, float, str]] = []
    size = 0
    for cue in cues:
        if chunk and (
            len(chunk) >= TRANSLATE_BATCH_CUES
            or size + len(cue[2]) > TRANSLATE_BATCH_CHARS
        ):
            chunks.append(chunk)
            chunk, size = [], 0
        chunk.append(cue)
        size += len(cue[2])
    if chunk:
        chunks.append(chunk)
    return chunks


def saved_subtitle_label(saved: dict) -> str:
    """Подпись языка субтитров из настроек; по умолчанию «Не сохранять»."""
    code = saved.get("subtitle_lang")
    for label, value in SUBTITLE_LANGS.items():
        if value and value == code:
            return label
    return "Не сохранять"


def saved_browser_label(saved: dict) -> str:
    """Подпись источника cookies из настроек; по умолчанию «Не использовать»."""
    code = saved.get("cookie_browser")
    for label, value in COOKIE_BROWSERS.items():
        if value and value == code:
            return label
    return "Не использовать"


def is_playlist_url(url: str) -> bool:
    """Ссылка ведёт на плейлист или канал YouTube, а не на отдельный ролик."""
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if "youtu" not in host:
        return False
    playlist = (parse_qs(parsed.query).get("list") or [""])[0]
    if playlist:
        # «Микс» (list=RD…) у ссылки на ролик — радиоподборка YouTube, а не плейлист:
        # иначе вместо одного ролика скачиваются сотни чужих видео.
        linked = bool(video_url(url)) or (host.endswith("youtu.be") and bool(parsed.path.strip("/")))
        if playlist.startswith("RD") and linked:
            return False
        return True
    return any(
        marker in parsed.path
        for marker in ("/playlist", "/@", "/channel/", "/user/", "/c/")
    )


def video_url(url: str) -> str:
    """id ролика из ссылки: watch?v=…, youtu.be/…, /shorts/…, /embed/…, /live/…

    Пусто, если ролика в ссылке нет (плейлист, канал, чужой сайт).
    """
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if "youtu" not in host:
        return ""
    query_id = (parse_qs(parsed.query).get("v") or [""])[0]
    if query_id:
        return query_id
    parts = [part for part in parsed.path.split("/") if part]
    if host.endswith("youtu.be") and parts:
        return parts[0]
    if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live", "v"):
        return parts[1]
    return ""


def progress_prefix(index: int, total: int) -> str:
    """«3 из 25 · » для нескольких файлов; пусто, если файл один."""
    return f"{index} из {total} · " if total > 1 else ""


def overall_percent(index: int, total: int, percent: float) -> float:
    """Готовность всей очереди с учётом доли текущего ролика."""
    return ((index - 1) + min(percent, 100.0) / 100) / total * 100


def format_labels(info: dict) -> list[str]:
    """«Лучшее» + реальные высоты видео: fps (от 50) и примерный размер вместе со звуком."""
    def size_of(fmt: dict) -> float:
        return fmt.get("filesize") or fmt.get("filesize_approx") or 0

    video: dict[int, tuple[float, float]] = {}
    audio_size = 0.0
    for fmt in info.get("formats") or []:
        if fmt.get("vcodec") in (None, "none"):
            audio_size = max(audio_size, size_of(fmt))
        elif fmt.get("height"):
            fps, size = fmt.get("fps") or 0, size_of(fmt)
            if fmt["height"] not in video or (fps, size) > video[fmt["height"]]:
                video[fmt["height"]] = (fps, size)

    labels = ["Лучшее"]
    for height in sorted(video, reverse=True):
        fps, size = video[height]
        label = f"{height}p"
        if fps >= 50:
            label += f" · {fps:.0f} fps"
        if size:
            label += f" · {human_size(size + audio_size)}"
        labels.append(label)
    return labels


JS_RUNTIME_BINARIES = {"deno": "deno", "node": "node", "quickjs": "qjs", "bun": "bun"}


def _js_runtime_paths(name: str) -> list[str]:
    """Где искать JS runtime: PATH и обычные папки установки на Windows."""
    binary = JS_RUNTIME_BINARIES[name]
    candidates = [shutil.which(binary)]
    folders: list[str] = []
    env = os.environ
    if name == "node":
        for key in ("ProgramFiles", "ProgramFiles(x86)"):
            if env.get(key):
                folders.append(str(Path(env[key]) / "nodejs"))
        if env.get("LOCALAPPDATA"):
            folders.append(str(Path(env["LOCALAPPDATA"]) / "Programs" / "nodejs"))
    elif name == "deno":
        folders.append(str(Path.home() / ".deno" / "bin"))
        if env.get("LOCALAPPDATA"):
            folders.append(str(Path(env["LOCALAPPDATA"]) / "deno"))
            folders.append(
                str(Path(env["LOCALAPPDATA"]) / "Microsoft" / "WinGet" / "Links")
            )
    elif name == "bun":
        folders.append(str(Path.home() / ".bun" / "bin"))
    for folder in folders:
        candidates.append(str(Path(folder) / f"{binary}.exe"))
    found: list[str] = []
    for item in candidates:
        if item and item not in found and Path(item).is_file():
            found.append(item)
    return found


@functools.lru_cache(maxsize=1)
def detect_js_runtimes() -> list[tuple[str, str, str]]:
    """Найти установленные JS runtime: [(имя, путь, версия)] по важности."""
    from yt_dlp.globals import supported_js_runtimes

    found: list[tuple[str, str, str]] = []
    for name in ("deno", "node", "quickjs", "bun"):
        runtime_cls = supported_js_runtimes.value.get(name)
        if not runtime_cls:
            continue
        for path in _js_runtime_paths(name):
            info = runtime_cls(path=path).info
            if info and info.supported:
                found.append((name, info.path, info.version))
                break
    return found


def apply_js_runtimes(options: dict) -> dict:
    """Отдать yt-dlp найденные JS runtime и разрешить решатель с GitHub."""
    runtimes = detect_js_runtimes()
    if runtimes:
        options["js_runtimes"] = {name: {"path": path} for name, path, _ in runtimes}
        # Без ejs:github yt-dlp не может скачать скрипт-решатель для найденного runtime.
        options["remote_components"] = ["ejs:github"]
    return options


def build_options(
    mode: str,
    video_quality: str,
    audio_format: str,
    audio_bitrate: str,
    out_dir: Path,
    progress_hook,
    postprocessor_hook,
    subtitles: str = "",
    cookies_from_browser: str = "",
    cookies_file: str = "",
    format_override: str = "",
) -> dict:
    """Настройки yt-dlp для выбранного режима, качества и формата."""
    options: dict = {
        "outtmpl": {"default": str(out_dir / "%(title).120B.%(ext)s")},
        "noplaylist": True,
        "windowsfilenames": True,
        "quiet": True,
        "no_warnings": False,
        "noprogress": True,
        "retries": 10,
        "fragment_retries": 10,
        "logger": YtDlpLogger(),
        "progress_hooks": [progress_hook],
        "postprocessor_hooks": [postprocessor_hook],
    }

    ffmpeg = find_ffmpeg()
    if ffmpeg:
        options["ffmpeg_location"] = ffmpeg

    # Файл cookies.txt важнее браузера: он работает там, где браузер не отдаёт cookies.
    if cookies_file:
        options["cookiefile"] = cookies_file
    elif cookies_from_browser:
        options["cookiesfrombrowser"] = (cookies_from_browser,)

    if subtitles:
        # Только выбранный язык; английский докачивается отдельно, если его нет.
        options["writesubtitles"] = True
        options["writeautomaticsub"] = True
        options["subtitleslangs"] = [subtitles]
        options["subtitlesformat"] = "srt/best"

    if mode == "audio":
        codec = (audio_format or "mp3").lower()
        lossless = codec in LOSSLESS_FORMATS or not audio_bitrate
        quality = "0" if lossless else audio_bitrate.split()[0]
        options["postprocessors"] = [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": codec,
                "preferredquality": quality,
            },
            {"key": "FFmpegMetadata", "add_metadata": True},
        ]
    else:
        options["merge_output_format"] = "mp4"

    options["format"] = format_override or format_attempts(mode, video_quality)[0]
    return apply_js_runtimes(options)


NOISE_MARKERS = (
    "cookies-from-browser",
    "how-do-i-pass-cookies",
    "exporting-youtube-cookies",
    "exporting youtube cookies",
)


class YtDlpLogger:
    """Предупреждения yt-dlp — в консоль; шум про cookies и простыни ошибок — прочь.

    Причина сбоя пишется в журнал программы в коротком виде (short_error).
    """

    def debug(self, message: str) -> None:
        pass

    def info(self, message: str) -> None:
        pass

    def warning(self, message: str) -> None:
        low = message.lower()
        if any(marker in low for marker in NOISE_MARKERS):
            return
        log_line(f"yt-dlp: {message}")
        if sys.stderr is None:  # сборка .exe без консоли
            return
        print(f"yt-dlp: {message}", file=sys.stderr)

    def error(self, message: str) -> None:
        pass


def apply_dark_titlebar(window: tk.Misc) -> None:
    """Тёмный заголовок окна в Windows 10/11 (если система поддерживает)."""
    try:
        import ctypes

        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        value = ctypes.c_int(1)
        for attribute in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (новая/старая сборка)
            if (
                ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)
                )
                == 0
            ):
                break
    except Exception:
        pass


def flash_taskbar(window: tk.Misc) -> None:
    """Мигание значка в панели задач, пока окно не активируют."""
    try:
        import ctypes
        from ctypes import wintypes

        class FlashInfo(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("hwnd", wintypes.HWND),
                ("dwFlags", wintypes.DWORD),
                ("uCount", wintypes.UINT),
                ("dwTimeout", wintypes.DWORD),
            ]

        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        # FLASHW_TRAY (2) | FLASHW_TIMERNOFG (0x0C): мигать, пока окно не активируют
        info = FlashInfo(ctypes.sizeof(FlashInfo), hwnd, 0x0E, 3, 0)
        ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
    except Exception:
        pass


def themed_text(parent: tk.Misc, **options) -> tk.Text:
    """Тёмное текстовое поле; переданные параметры перекрывают окраску."""
    settings = {
        "background": PANEL,
        "foreground": FG,
        "insertbackground": FG,
        "selectbackground": ACCENT,
        "selectforeground": "#ffffff",
        "highlightthickness": 1,
        "highlightbackground": BORDER,
        "highlightcolor": ACCENT,
        "relief": "flat",
    }
    settings.update(options)
    return tk.Text(parent, **settings)


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(
            f"YouTube — видео и аудио · yt-dlp {yt_dlp.version.__version__} · "
            f"сборка {build_stamp()}"
        )
        self.geometry("880x830")
        self.minsize(780, 700)
        self.configure(background=BG)
        self.events: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.probe_thread: threading.Thread | None = None
        self.updater: threading.Thread | None = None
        self.cancel_event = threading.Event()
        self.probed_url: str | None = None
        self.failed_links: list[str] = []

        self._init_style()
        self._build_widgets()
        self.update_controls()  # блокировки под сохранённые режим и формат
        self.append_log(
            f"yt-dlp {yt_dlp.version.__version__} · "
            f"{'движок из engine' if ENGINE_USED else 'встроенный движок'} · "
            f"сборка {build_stamp()}"
        )
        runtimes = detect_js_runtimes()
        if runtimes:
            self.append_log(
                "JS runtime: "
                + ", ".join(f"{name} {version}" for name, _, version in runtimes)
            )
        else:
            self.append_log(
                "JS runtime не найден (нужен Deno или Node.js 22+) — "
                "часть форматов YouTube может быть недоступна"
            )
        saved_queue = load_queue()
        if saved_queue["pending"]:
            self.url_text.insert("1.0", "\n".join(saved_queue["pending"]))
            self.append_log(
                f"Восстановлена очередь: {len(saved_queue['pending'])} ссылок — "
                "нажмите «Скачать»"
            )
        if saved_queue["failed"]:
            self.failed_links = list(saved_queue["failed"])
            self._update_retry_button()
            self.append_log(
                f"Остались ошибки прошлого запуска: {len(self.failed_links)} — "
                "кнопка «Повторить ошибки»"
            )
        self.after(1500, self._start_update_check)

        DEFAULT_DIR.mkdir(parents=True, exist_ok=True)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.update_idletasks()
        apply_dark_titlebar(self)
        self.after(100, self._poll_events)

    # --- оформление ---
    def _init_style(self) -> None:
        style = ttk.Style(self)
        style.theme_use("clam")  # только эта тема нормально красится в тёмное

        style.configure(
            ".",
            background=BG,
            foreground=FG,
            fieldbackground=PANEL,
            bordercolor=BORDER,
            focuscolor=ACCENT,
            font=("Segoe UI", 10),
        )
        # фон/текст кадров и меток наследуется от "." — отдельные стили не нужны
        style.configure("Title.TLabel", foreground="#ffffff", font=("Segoe UI", 16, "bold"))
        style.configure("Muted.TLabel", foreground=MUTED, font=("Segoe UI", 9))
        style.configure("Ok.TLabel", foreground=OK_FG, font=("Segoe UI", 9))
        style.configure("Err.TLabel", foreground=ACCENT_HOVER, font=("Segoe UI", 9))

        style.configure(
            "TButton",
            background=BTN,
            lightcolor=BTN,
            darkcolor=BTN,
            bordercolor=BORDER,
            padding=(10, 7),
        )
        style.map(
            "TButton",
            background=[("pressed", BTN_PRESSED), ("active", BTN_HOVER)],
            foreground=[("disabled", DISABLED_FG)],
        )
        style.configure(
            "Accent.TButton",
            background=ACCENT,
            foreground="#ffffff",
            bordercolor=ACCENT,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            font=("Segoe UI", 10, "bold"),
            padding=(10, 9),
        )
        style.map(
            "Accent.TButton",
            background=[("pressed", ACCENT_PRESSED), ("active", ACCENT_HOVER), ("disabled", ACCENT_OFF)],
            foreground=[("disabled", ACCENT_OFF_FG)],
        )

        style.configure(
            "TEntry",
            fieldbackground=PANEL,
            foreground=FG,
            insertcolor=FG,
            bordercolor=BORDER,
            lightcolor=PANEL,
            darkcolor=PANEL,
            padding=6,
        )
        style.map(
            "TEntry",
            fieldbackground=[("disabled", FIELD_OFF)],
            foreground=[("disabled", DISABLED_FG)],
            bordercolor=[("focus", ACCENT)],
        )

        style.configure(
            "TCombobox",
            background=BTN,
            fieldbackground=PANEL,
            foreground=FG,
            bordercolor=BORDER,
            arrowcolor=MUTED,
            lightcolor=PANEL,
            darkcolor=PANEL,
            selectbackground=PANEL,
            selectforeground=FG,
            padding=5,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", PANEL), ("disabled", FIELD_OFF)],
            foreground=[("disabled", DISABLED_FG)],
            background=[("active", BTN_HOVER)],
            arrowcolor=[("disabled", DISABLED_FG), ("!disabled", FG)],
        )

        style.configure("TRadiobutton", padding=(0, 4))
        style.map(
            "TRadiobutton",
            foreground=[("disabled", DISABLED_FG)],
            indicatorbackground=[("selected", ACCENT), ("!selected", PANEL)],
            indicatorforeground=[("selected", "#ffffff")],
        )

        style.configure(
            "Accent.Horizontal.TProgressbar",
            troughcolor=PANEL,
            bordercolor=BG,
            background=ACCENT,
            lightcolor=ACCENT,
            darkcolor=ACCENT,
            thickness=9,
        )
        style.configure(
            "Vertical.TScrollbar",
            background=BTN,
            troughcolor=BG,
            bordercolor=BG,
            arrowcolor=MUTED,
            gripcount=0,
            lightcolor=BTN,
            darkcolor=BTN,
        )
        style.map("Vertical.TScrollbar", background=[("active", BTN_HOVER)])

        # выпадающие списки combobox — это обычные Tk listbox
        self.option_add("*TCombobox*Listbox.background", PANEL)
        self.option_add("*TCombobox*Listbox.foreground", FG)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        self.option_add("*TCombobox*Listbox.borderWidth", 0)

    # --- интерфейс ---
    def _build_widgets(self) -> None:
        saved = load_settings()
        root = ttk.Frame(self, padding=18)
        root.pack(fill="both", expand=True)
        root.columnconfigure(0, weight=1)

        header = ttk.Frame(root)
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text="Скачивание с YouTube", style="Title.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.update_button = ttk.Button(
            header,
            text="Обновить движок",
            command=self.update_engine,
            width=17,
        )
        self.update_button.grid(row=0, column=1, sticky="e")
        ttk.Label(
            root,
            text="Вставьте ссылки (по одной в строке) — плейлист скачается целиком, нажмите «Скачать».",
            style="Muted.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(2, 14))

        url_row = ttk.Frame(root)
        url_row.grid(row=2, column=0, sticky="ew")
        url_row.columnconfigure(0, weight=1)
        self.url_text = themed_text(
            url_row, height=3, wrap="char", font=("Segoe UI", 10), padx=8, pady=6
        )
        self.url_text.grid(row=0, column=0, sticky="ew")
        self.url_text.bind("<Return>", self._start_from_links)
        ttk.Button(url_row, text="Вставить", command=self.paste_url, width=10).grid(
            row=0, column=1, sticky="n", padx=(8, 0)
        )
        self.url_text.focus_set()

        mode_row = ttk.Frame(root)
        mode_row.grid(row=3, column=0, sticky="ew", pady=(14, 0))
        self.mode_var = tk.StringVar(
            value="audio" if saved.get("mode") == "audio" else "video"
        )
        ttk.Radiobutton(
            mode_row,
            text="Видео (MP4)",
            value="video",
            variable=self.mode_var,
            command=self.update_controls,
        ).grid(row=0, column=0, sticky="w")
        ttk.Radiobutton(
            mode_row,
            text="Аудио",
            value="audio",
            variable=self.mode_var,
            command=self.update_controls,
        ).grid(row=0, column=1, sticky="w", padx=(22, 0))

        settings_row = ttk.Frame(root)
        settings_row.grid(row=4, column=0, sticky="ew", pady=(10, 0))

        ttk.Label(settings_row, text="Качество видео", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        saved_height = video_height(
            str(saved.get("video_height") or saved.get("video_quality") or "")
        )
        self.video_quality_var = tk.StringVar(value=quality_label(saved_height, VIDEO_QUALITIES))
        self.video_quality_box = ttk.Combobox(
            settings_row,
            textvariable=self.video_quality_var,
            values=VIDEO_QUALITIES,
            state="readonly",
            width=24,
        )
        self.video_quality_box.grid(row=1, column=0, sticky="w", pady=(3, 0))
        ttk.Button(settings_row, text="Форматы", command=self.probe_formats, width=10).grid(
            row=1, column=3, sticky="w", padx=(8, 0), pady=(3, 0)
        )

        ttk.Label(settings_row, text="Формат аудио", style="Muted.TLabel").grid(
            row=0, column=1, sticky="w", padx=(22, 0)
        )
        self.audio_format_var = tk.StringVar(
            value=saved_choice(saved, "audio_format", AUDIO_FORMATS, AUDIO_FORMATS[0])
        )
        self.audio_format_box = ttk.Combobox(
            settings_row,
            textvariable=self.audio_format_var,
            values=AUDIO_FORMATS,
            state="disabled",
            width=9,
        )
        self.audio_format_box.grid(row=1, column=1, sticky="w", padx=(22, 0), pady=(3, 0))
        self.audio_format_box.bind("<<ComboboxSelected>>", lambda _e: self.update_controls())

        ttk.Label(settings_row, text="Битрейт", style="Muted.TLabel").grid(
            row=0, column=2, sticky="w", padx=(22, 0)
        )
        self.audio_bitrate_var = tk.StringVar(
            value=saved_choice(saved, "audio_bitrate", AUDIO_BITRATES, AUDIO_BITRATES[0])
        )
        self.audio_bitrate_box = ttk.Combobox(
            settings_row,
            textvariable=self.audio_bitrate_var,
            values=AUDIO_BITRATES,
            state="disabled",
            width=11,
        )
        self.audio_bitrate_box.grid(row=1, column=2, sticky="w", padx=(22, 0), pady=(3, 0))

        dir_row = ttk.Frame(root)
        dir_row.grid(row=5, column=0, sticky="ew", pady=(14, 0))
        dir_row.columnconfigure(0, weight=1)
        saved_dir = saved.get("dir")
        if not isinstance(saved_dir, str) or not saved_dir.strip():
            saved_dir = str(DEFAULT_DIR)
        self.dir_var = tk.StringVar(value=saved_dir)
        ttk.Entry(dir_row, textvariable=self.dir_var).grid(row=0, column=0, sticky="ew", ipady=2)
        ttk.Button(dir_row, text="Обзор…", command=self.choose_dir, width=10).grid(
            row=0, column=1, padx=(8, 0)
        )
        ttk.Button(dir_row, text="Открыть папку", command=self.open_dir, width=15).grid(
            row=0, column=2, padx=(8, 0)
        )

        sub_row = ttk.Frame(root)
        sub_row.grid(row=6, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(sub_row, text="Субтитры", style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        self.subtitle_var = tk.StringVar(value=saved_subtitle_label(saved))
        ttk.Combobox(
            sub_row,
            textvariable=self.subtitle_var,
            values=list(SUBTITLE_LANGS),
            state="readonly",
            width=18,
        ).grid(row=0, column=1, padx=(8, 0))
        ttk.Label(
            sub_row, text=".srt и .txt с таймкодами рядом с файлом", style="Muted.TLabel"
        ).grid(row=0, column=2, padx=(10, 0))

        cookie_row = ttk.Frame(root)
        cookie_row.grid(row=7, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(cookie_row, text="Cookies из браузера", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.cookie_browser_var = tk.StringVar(value=saved_browser_label(saved))
        ttk.Combobox(
            cookie_row,
            textvariable=self.cookie_browser_var,
            values=list(COOKIE_BROWSERS),
            state="readonly",
            width=18,
        ).grid(row=0, column=1, padx=(8, 0))
        ttk.Label(
            cookie_row,
            text="для проверки входа; если браузер не отдаёт cookies — Firefox",
            style="Muted.TLabel",
        ).grid(row=0, column=2, padx=(10, 0))

        cookies_file_row = ttk.Frame(root)
        cookies_file_row.grid(row=8, column=0, sticky="ew", pady=(6, 0))
        cookies_file_row.columnconfigure(1, weight=1)
        ttk.Label(cookies_file_row, text="Файл cookies", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.cookies_file_var = tk.StringVar(value=str(saved.get("cookies_file") or ""))
        ttk.Entry(cookies_file_row, textvariable=self.cookies_file_var).grid(
            row=0, column=1, sticky="ew", padx=(8, 0), ipady=2
        )
        ttk.Button(
            cookies_file_row, text="Выбрать…", command=self.choose_cookies_file, width=10
        ).grid(row=0, column=2, padx=(8, 0))
        ttk.Button(
            cookies_file_row,
            text="Сбросить",
            command=lambda: self.cookies_file_var.set(""),
            width=10,
        ).grid(row=0, column=3, padx=(8, 0))
        ttk.Label(
            cookies_file_row,
            text="cookies.txt в формате Netscape; если указан — используется вместо браузера",
            style="Muted.TLabel",
        ).grid(row=1, column=0, columnspan=4, sticky="w", pady=(3, 0))

        trim_row = ttk.Frame(root)
        trim_row.grid(row=9, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(trim_row, text="Обрезка", style="Muted.TLabel").grid(row=0, column=0, sticky="w")
        self.trim_start_var = tk.StringVar(value=saved_timecode(saved, "trim_start"))
        self.trim_end_var = tk.StringVar(value=saved_timecode(saved, "trim_end"))
        ttk.Entry(trim_row, textvariable=self.trim_start_var, width=10).grid(
            row=0, column=1, padx=(8, 0)
        )
        ttk.Label(trim_row, text="—", style="Muted.TLabel").grid(row=0, column=2, padx=6)
        ttk.Entry(trim_row, textvariable=self.trim_end_var, width=10).grid(row=0, column=3)
        ttk.Label(
            trim_row, text="ЧЧ:ММ:СС, пусто — без ограничения", style="Muted.TLabel"
        ).grid(row=0, column=4, padx=(10, 0))

        playlist_row = ttk.Frame(root)
        playlist_row.grid(row=10, column=0, sticky="ew", pady=(10, 0))
        ttk.Label(playlist_row, text="Плейлист", style="Muted.TLabel").grid(
            row=0, column=0, sticky="w"
        )
        self.playlist_from_var = tk.StringVar(
            value=saved_playlist_number(saved, "playlist_from")
        )
        self.playlist_to_var = tk.StringVar(
            value=saved_playlist_number(saved, "playlist_to")
        )
        ttk.Label(playlist_row, text="с №", style="Muted.TLabel").grid(
            row=0, column=1, padx=(8, 0)
        )
        ttk.Entry(playlist_row, textvariable=self.playlist_from_var, width=6).grid(
            row=0, column=2, padx=(4, 0)
        )
        ttk.Label(playlist_row, text="по №", style="Muted.TLabel").grid(
            row=0, column=3, padx=(8, 0)
        )
        ttk.Entry(playlist_row, textvariable=self.playlist_to_var, width=6).grid(
            row=0, column=4, padx=(4, 0)
        )
        ttk.Label(
            playlist_row,
            text="пусто — весь плейлист; на одиночные ссылки не влияет",
            style="Muted.TLabel",
        ).grid(row=0, column=5, padx=(10, 0))

        buttons = ttk.Frame(root)
        buttons.grid(row=11, column=0, sticky="ew", pady=(16, 12))
        buttons.columnconfigure(0, weight=1)
        self.download_button = ttk.Button(
            buttons, text="Скачать", command=self.start_download, style="Accent.TButton"
        )
        self.download_button.grid(row=0, column=0, sticky="ew")
        self.cancel_button = ttk.Button(
            buttons, text="Отмена", command=self.cancel_download, state="disabled", width=12
        )
        self.cancel_button.grid(row=0, column=1, padx=(8, 0))
        self.retry_button = ttk.Button(
            buttons,
            text="Повторить ошибки",
            command=self.retry_failed,
            state="disabled",
            width=22,
        )
        self.retry_button.grid(row=0, column=2, padx=(8, 0))

        self.progress = ttk.Progressbar(
            root, mode="determinate", maximum=100, style="Accent.Horizontal.TProgressbar"
        )
        self.progress.grid(row=12, column=0, sticky="ew")

        self.status_var = tk.StringVar(value="Готово к работе")
        self.status_label = ttk.Label(root, textvariable=self.status_var, style="Muted.TLabel")
        self.status_label.grid(row=13, column=0, sticky="w", pady=(8, 12))

        log_frame = ttk.Frame(root)
        log_frame.grid(row=14, column=0, sticky="nsew")
        root.rowconfigure(14, weight=1)
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log = themed_text(
            log_frame,
            height=10,
            wrap="word",
            font=("Consolas", 9),
            background=LOG_BG,
            foreground=LOG_FG,
            highlightcolor=BORDER,
            state="disabled",
        )
        self.log.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log.yview)
        scroll.grid(row=0, column=1, sticky="ns", padx=(6, 0))
        self.log.configure(yscrollcommand=scroll.set)

        self.bind("<Return>", lambda _event: self.start_download())

    # --- действия ---
    def update_controls(self) -> None:
        """Активны только настройки выбранного режима; у lossless-форматов нет битрейта."""
        audio_mode = self.mode_var.get() == "audio"
        lossless = self.audio_format_var.get().lower() in LOSSLESS_FORMATS

        if lossless:
            self.audio_bitrate_var.set(LOSSLESS_LABEL)
        elif self.audio_bitrate_var.get() not in AUDIO_BITRATES:
            self.audio_bitrate_var.set(AUDIO_BITRATES[0])

        self.video_quality_box.configure(state="readonly" if not audio_mode else "disabled")
        self.audio_format_box.configure(state="readonly" if audio_mode else "disabled")
        self.audio_bitrate_box.configure(
            state="readonly" if audio_mode and not lossless else "disabled"
        )

    def save_settings(self) -> None:
        """Запомнить настройки в settings.json рядом с программой."""
        data = {
            "dir": self.dir_var.get().strip(),
            "mode": self.mode_var.get(),
            "video_height": video_height(self.video_quality_var.get()) or 0,
            "audio_format": self.audio_format_var.get(),
            "audio_bitrate": self.audio_bitrate_var.get(),
            "trim_start": self.trim_start_var.get().strip(),
            "trim_end": self.trim_end_var.get().strip(),
            "playlist_from": self.playlist_from_var.get().strip(),
            "playlist_to": self.playlist_to_var.get().strip(),
            "subtitle_lang": self.subtitle_code(),
            "cookie_browser": self.cookie_code(),
            "cookies_file": self.cookies_file_var.get().strip(),
        }
        try:
            SETTINGS_PATH.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        except OSError:
            pass  # папка только для чтения — загрузке это не мешает

    def _on_close(self) -> None:
        self.save_settings()
        self.destroy()

    def paste_url(self) -> None:
        try:
            text = self.clipboard_get().strip()
        except tk.TclError:
            return
        if not text:
            return
        self.url_text.delete("1.0", "end")
        self.url_text.insert("1.0", text)
        self.probe_formats()

    def links(self) -> list[str]:
        """Ссылки из поля: по одной в строке, дубликаты отбрасываются."""
        return list(dict.fromkeys(self.url_text.get("1.0", "end").split()))

    def _start_from_links(self, _event: tk.Event) -> str:
        self.start_download()
        return "break"

    def probe_formats(self) -> None:
        """Узнать реальные качества первой ссылки: высоты, fps, примерный размер."""
        links = self.links()
        if not links:
            messagebox.showwarning("Нет ссылки", "Вставьте ссылку на видео YouTube.")
            return
        url = links[0]
        if url == self.probed_url or (self.probe_thread and self.probe_thread.is_alive()):
            return
        self.set_status("Смотрю доступные форматы…")
        self.probe_thread = threading.Thread(
            target=self._probe_worker,
            args=(url, self.cookie_code(), self.cookies_path()),
            daemon=True,
        )
        self.probe_thread.start()

    def _probe_worker(self, url: str, browser: str = "", cookies_file: str = "") -> None:
        options = apply_js_runtimes(
            {"quiet": True, "no_warnings": True, "noplaylist": True}
        )
        if cookies_file:
            options["cookiefile"] = cookies_file
        elif browser:
            options["cookiesfrombrowser"] = (browser,)
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=False)
        except Exception as exc:
            self.events.put(("probe_error", str(exc)))
            return
        self.events.put(("formats", url, format_labels(info or {})))

    def _apply_quality_labels(self, labels: list[str]) -> None:
        """Обновить список качеств, сохранив выбранную высоту, и состояния полей."""
        height = video_height(self.video_quality_var.get())
        self.video_quality_box.configure(values=labels)
        self.video_quality_var.set(quality_label(height, labels))
        self.update_controls()

    def set_status(self, text: str, kind: str = "muted") -> None:
        """Строка состояния; kind: muted, ok или err."""
        self.status_var.set(text)
        style = {"ok": "Ok.TLabel", "err": "Err.TLabel"}.get(kind, "Muted.TLabel")
        if self.status_label.cget("style") != style:
            self.status_label.configure(style=style)

    def cancel_download(self) -> None:
        if not (self.worker and self.worker.is_alive()):
            return
        self.cancel_event.set()
        self.cancel_button.configure(state="disabled")
        self.set_status("Отменяю…")

    def update_engine(self) -> None:
        """Обновить yt-dlp в окружении программы; применится после перезапуска."""
        if self._busy():
            messagebox.showinfo("Подождите", "Сначала дождитесь окончания текущей операции.")
            return
        self.update_button.configure(state="disabled", text="Обновляю…")
        self.set_status("Обновляю yt-dlp…")
        self.updater = threading.Thread(target=self._update_worker, daemon=True)
        self.updater.start()

    def _start_update_check(self) -> None:
        """Мягкая проверка: есть ли на PyPI свежее yt-dlp (ничего не качаем)."""
        threading.Thread(target=self._update_check_worker, daemon=True).start()

    def _update_check_worker(self) -> None:
        current = yt_dlp.version.__version__
        try:
            latest = fetch_latest_version()
        except Exception as exc:  # нет сети — просто пропускаем, без ошибок в окне
            log_line(f"проверка обновлений не удалась: {exc}")
            return
        if version_tuple(latest) > version_tuple(current):
            self.events.put(
                (
                    "notice",
                    f"Доступен yt-dlp {latest} (у вас {current}) — "
                    "можно обновить кнопкой «Обновить движок».",
                )
            )
        else:
            log_line(f"yt-dlp актуален: {current}")

    def _update_worker(self) -> None:
        if FROZEN:
            try:
                version = install_engine(
                    ENGINE_DIR, lambda text: self.events.put(("log", text))
                )
            except Exception as exc:
                self.events.put(("engine", False, short_error(str(exc))))
                return
            self.events.put(("engine", True, f"yt-dlp {version} лежит в папке engine"))
            return
        command = [
            sys.executable,
            "-m",
            "pip",
            "install",
            "--upgrade",
            "--disable-pip-version-check",
            "yt-dlp",
        ]
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
            )
        except Exception as exc:
            self.events.put(("engine", False, str(exc)))
            return
        output = (result.stdout or "") + (result.stderr or "")
        tail = [line.strip() for line in output.splitlines() if line.strip()][-2:]
        self.events.put(("engine", result.returncode == 0, "\n".join(tail)))

    def choose_dir(self) -> None:
        folder = filedialog.askdirectory(
            title="Куда сохранять", initialdir=self.dir_var.get() or str(APP_DIR)
        )
        if folder:
            self.dir_var.set(folder)

    def open_dir(self) -> None:
        folder = Path(self.dir_var.get().strip() or DEFAULT_DIR)
        folder.mkdir(parents=True, exist_ok=True)
        try:
            import os

            os.startfile(folder)  # type: ignore[attr-defined]
        except Exception as exc:  # pragma: no cover - только Windows
            messagebox.showerror("Не удалось открыть папку", str(exc))

    def append_log(self, line: str) -> None:
        log_line(line)
        self.log.configure(state="normal")
        self.log.insert("end", line + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def subtitle_code(self) -> str:
        """Код языка субтитров; пусто — не сохранять."""
        return SUBTITLE_LANGS.get(self.subtitle_var.get(), "")

    def cookie_code(self) -> str:
        """Браузер для cookies; пусто — не брать их из браузера."""
        return COOKIE_BROWSERS.get(self.cookie_browser_var.get(), "")

    def cookies_path(self) -> str:
        """Путь к cookies.txt из поля; пусто — файл не используется."""
        path = self.cookies_file_var.get().strip()
        return path if path and Path(path).is_file() else ""

    def choose_cookies_file(self) -> None:
        """Выбрать cookies.txt (формат Netscape) для проверки входа."""
        path = filedialog.askopenfilename(
            title="Выберите cookies.txt",
            initialdir=str(APP_DIR),
            filetypes=[("Cookies", "*.txt"), ("Все файлы", "*.*")],
        )
        if path:
            self.cookies_file_var.set(path)

    def trim_range(self) -> tuple[int | None, int | None]:
        """Начало и конец обрезки в секундах (None — без ограничения)."""
        return parse_timecode(self.trim_start_var.get()), parse_timecode(self.trim_end_var.get())

    def playlist_range(self) -> tuple[int | None, int | None]:
        """Номера «с» и «по» для роликов плейлиста (None — без ограничения)."""
        return (
            parse_playlist_number(self.playlist_from_var.get(), "с"),
            parse_playlist_number(self.playlist_to_var.get(), "по"),
        )

    def _busy(self) -> bool:
        """Идёт загрузка или обновление движка."""
        return bool(
            (self.worker and self.worker.is_alive())
            or (self.updater and self.updater.is_alive())
        )

    def start_download(self) -> None:
        if self._busy():
            return
        links = self.links()
        if not links:
            messagebox.showwarning("Нет ссылки", "Вставьте ссылку на видео YouTube.")
            return
        bad = [link for link in links if "youtu" not in link and not link.startswith("http")]
        if bad:
            messagebox.showwarning(
                "Проверьте ссылку",
                "Похоже, это не ссылки на YouTube:\n" + "\n".join(bad[:5]),
            )
            return
        self._begin_download(links)

    def retry_failed(self) -> None:
        """Повторить только ролики, которые не скачались в прошлый раз."""
        if self._busy() or not self.failed_links:
            return
        links = list(self.failed_links)
        self.append_log(f"— Повтор ошибок: {len(links)}")
        self._begin_download(links)

    def _begin_download(self, links: list[str]) -> None:
        """Проверить настройки и запустить очередь из переданных ссылок."""

        try:
            start, end = self.trim_range()
        except ValueError as exc:
            messagebox.showwarning("Проверьте обрезку", str(exc))
            return
        if end is not None and end <= (start or 0):
            messagebox.showwarning("Проверьте обрезку", "Конец должен быть позже начала.")
            return

        try:
            playlist_from, playlist_to = self.playlist_range()
        except ValueError as exc:
            messagebox.showwarning("Проверьте диапазон плейлиста", str(exc))
            return
        if playlist_from and playlist_to and playlist_from > playlist_to:
            messagebox.showwarning(
                "Проверьте диапазон плейлиста", "Номер «с» больше номера «по»."
            )
            return

        out_dir = Path(self.dir_var.get().strip() or DEFAULT_DIR)

        if not find_ffmpeg():
            messagebox.showerror(
                "Нет ffmpeg",
                "Не найден ffmpeg: без него не получится ни конвертация аудио, ни склейка видео.\n"
                "Выполните в папке программы:\n"
                ".venv\\Scripts\\python.exe -m pip install imageio-ffmpeg",
            )
            return

        settings = self.current_settings()
        cookies_file = settings.get("cookies_file", "").strip()
        if cookies_file and not Path(cookies_file).is_file():
            messagebox.showwarning(
                "Файл cookies не найден",
                f"Нет файла:\n{cookies_file}\n\n"
                "Выберите cookies.txt заново или очистите поле «Файл cookies».",
            )
            return
        if cookies_file:
            log_line(f"cookies: файл {cookies_file}")
        elif settings.get("cookie_browser"):
            log_line(f"cookies: браузер {settings['cookie_browser']}")
        self.failed_links = []
        self._update_retry_button()
        self.cancel_event.clear()
        self.download_button.configure(state="disabled", text="Скачиваю…")
        self.cancel_button.configure(state="normal")
        self.progress.configure(value=0)
        if any(is_playlist_url(link) for link in links):
            status = "Готовлю список роликов…"
        elif len(links) == 1:
            status = "Получаю информацию о видео…"
        else:
            status = f"Скачиваю {len(links)} ссылок…"
        self.set_status(status)

        self.worker = threading.Thread(
            target=self._download_worker,
            args=(links, settings, out_dir),
            daemon=True,
        )
        self.worker.start()

    def current_settings(self) -> dict:
        """Выбранные параметры в виде, который понимает build_options."""
        trim = self.trim_range()
        playlist_from, playlist_to = self.playlist_range()
        subtitle_lang = self.subtitle_code()
        if self.mode_var.get() == "audio":
            codec = self.audio_format_var.get()
            lossless = codec.lower() in LOSSLESS_FORMATS
            bitrate = "" if lossless else self.audio_bitrate_var.get()
            return {
                "mode": "audio",
                "video_quality": "",
                "audio_format": codec,
                "audio_bitrate": bitrate,
                "trim": trim,
                "playlist_from": playlist_from,
                "playlist_to": playlist_to,
                "subtitle_lang": subtitle_lang,
                "cookie_browser": self.cookie_code(),
                "cookies_file": self.cookies_file_var.get().strip(),
                "summary": f"аудио {codec}" if lossless else f"аудио {codec}, {bitrate}",
            }
        quality = self.video_quality_var.get()
        return {
            "mode": "video",
            "video_quality": quality,
            "audio_format": "",
            "audio_bitrate": "",
            "trim": trim,
            "playlist_from": playlist_from,
            "playlist_to": playlist_to,
            "subtitle_lang": subtitle_lang,
            "cookie_browser": self.cookie_code(),
            "cookies_file": self.cookies_file_var.get().strip(),
            "summary": f"видео MP4, {quality}",
        }

    def _expand_playlist(self, url: str, browser: str = "", cookies_file: str = "") -> list[str]:
        """Список ссылок на ролики плейлиста (без скачивания)."""
        options = {"quiet": True, "no_warnings": True, "extract_flat": "in_playlist"}
        if cookies_file:
            options["cookiefile"] = cookies_file
        elif browser:
            options["cookiesfrombrowser"] = (browser,)
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
        if not info or info.get("_type") != "playlist":
            return []
        links: list[str] = []
        for entry in info.get("entries") or []:
            if not entry:
                continue
            link = entry.get("url") or entry.get("webpage_url") or ""
            if not link.startswith("http") and entry.get("id"):
                link = f"https://www.youtube.com/watch?v={entry['id']}"
            if link.startswith("http"):
                links.append(link)
        return list(dict.fromkeys(links))

    def _download_worker(self, links: list[str], settings: dict, out_dir: Path) -> None:
        """Разворачивает плейлисты и качает по очереди; отмена — через cancel_event."""
        emit = self.events.put
        items: list[str] = []
        errors: list[tuple[str, str]] = []

        for url in links:
            if self.cancel_event.is_set():
                break
            if not is_playlist_url(url):
                items.append(url)
                continue
            emit(("log", f"→ плейлист: {url}"))
            try:
                entries = self._expand_playlist(
                    url,
                    settings.get("cookie_browser", ""),
                    settings.get("cookies_file", ""),
                )
                reason = "В плейлисте нет доступных роликов."
            except Exception as exc:
                entries, reason = [], short_error(str(exc))
                log_line(f"плейлист {url}: {exc}")
            if not entries:
                if video_url(url):
                    emit(("log", "  плейлист недоступен — качаю сам ролик"))
                    items.append(url)
                else:
                    errors.append((url, reason))
                    emit(("log", f"✗ Плейлист недоступен: {reason}"))
                continue
            total_entries = len(entries)
            first, last = playlist_slice(
                total_entries,
                settings.get("playlist_from"),
                settings.get("playlist_to"),
            )
            if first > last:
                reason = (
                    f"Диапазон не попадает в плейлист "
                    f"(в нём {total_entries} роликов)."
                )
                errors.append((url, reason))
                emit(("log", f"✗ Плейлист: {reason}"))
                continue
            chosen = entries[first - 1 : last]
            note = ""
            if first != 1 or last != total_entries:
                note = f", беру с {first} по {last} ({len(chosen)} шт.)"
            emit(("log", f"  роликов: {total_entries}{note}"))
            items.extend(chosen)

        total = len(items)
        finished = 0
        skipped_count = 0
        handled = 0

        def save_state(done: int) -> None:
            """Сохранить остаток очереди и ошибки — для следующего запуска."""
            save_queue(list(items[done:]), [error_url for error_url, _ in errors])

        if total:
            emit(("log", f"Всего к загрузке: {total}"))
        save_state(0)

        for index, url in enumerate(items, 1):
            if self.cancel_event.is_set():
                break
            prefix = progress_prefix(index, total)
            emit(("log", f"→ {prefix}{url}  [{settings['summary']}]"))
            try:
                path, was_skipped = self._download_one(
                    url, settings, out_dir, index, total
                )
            except Exception as exc:  # отмена, yt_dlp.utils.DownloadError и прочее
                if self.cancel_event.is_set():
                    break
                message = short_error(str(exc))
                log_line(f"✗ {url}: {exc}")
                errors.append((url, message))
                emit(("log", f"{prefix}✗ {message}"))
                handled += 1
                save_state(handled)
                continue
            finished += 1
            if was_skipped:
                skipped_count += 1
            else:
                emit(("log", f"{prefix}✓ Сохранено: {path}"))
            handled += 1
            save_state(handled)
        save_state(handled)

        emit(
            (
                "finished",
                finished,
                total,
                skipped_count,
                errors,
                self.cancel_event.is_set(),
            )
        )

    def _download_one(
        self,
        url: str,
        settings: dict,
        out_dir: Path,
        index: int,
        total: int,
    ) -> tuple[Path, bool]:
        """Скачать один ролик; возвращает путь и признак пропуска. Отмена — cancel_event.

        Готовый файл из archive.json пропускается, только если совпали ролик,
        режим/качество, обрезка и папка.
        """
        emit = self.events.put
        prefix = progress_prefix(index, total)

        def progress_hook(data: dict) -> None:
            if self.cancel_event.is_set():
                raise DownloadCancelled("Загрузка отменена")
            status = data.get("status")
            if status == "downloading":
                total_bytes = data.get("total_bytes") or data.get("total_bytes_estimate")
                done = data.get("downloaded_bytes") or 0
                percent = min(100.0, (done / total_bytes * 100) if total_bytes else 0.0)
                parts = [f"{percent:5.1f}%"]
                if total_bytes:
                    parts.append(f"{human_size(done)} из {human_size(total_bytes)}")
                if data.get("speed"):
                    parts.append(f"{human_size(data['speed'])}/с")
                if data.get("eta") is not None:
                    parts.append(f"осталось {human_time(data['eta'])}")
                text = prefix + "Скачиваю: " + " · ".join(parts)
                title = (data.get("info_dict") or {}).get("title") or ""
                if title:
                    text += f" — {title}"
                emit(("progress", overall_percent(index, total, percent), text))
            elif status == "finished":
                emit(
                    (
                        "progress",
                        overall_percent(index, total, 100),
                        prefix + "Файл скачан, обрабатываю…",
                    )
                )

        def postprocessor_hook(data: dict) -> None:
            name = data.get("postprocessor") if data.get("status") == "started" else ""
            if name:
                emit(("log", f"{prefix}Обработка: {name}"))

        out_dir.mkdir(parents=True, exist_ok=True)
        archived = self._archived_file(url, settings, out_dir)
        if archived:
            self._report_skip(archived, index, total)
            return archived, True
        parts_before = set(out_dir.glob("*.part")) if out_dir.exists() else set()
        attempts = format_attempts(settings["mode"], settings["video_quality"])
        for attempt, fmt in enumerate(attempts):
            options = build_options(
                settings["mode"],
                settings["video_quality"],
                settings["audio_format"],
                settings["audio_bitrate"],
                out_dir,
                progress_hook,
                postprocessor_hook,
                subtitles=settings["subtitle_lang"],
                cookies_from_browser=settings.get("cookie_browser", ""),
                cookies_file=settings.get("cookies_file", ""),
                format_override=fmt,
            )
            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(url, download=True)
                    if not info:
                        raise RuntimeError("Не удалось получить данные о видео.")
                    requested = info.get("requested_downloads") or []
                    path = Path(
                        requested[0].get("filepath") or ydl.prepare_filename(info)
                    )
                break
            except Exception as exc:
                if self.cancel_event.is_set():
                    raise
                # Убрать частичный файл неудавшейся попытки, чтобы не оставлять
                # «осиротевший» .part рядом с готовым результатом.
                for part in out_dir.glob("*.part"):
                    if part not in parts_before:
                        try:
                            part.unlink()
                        except OSError:
                            pass
                if attempt + 1 >= len(attempts) or not should_retry_format(str(exc)):
                    raise
                reason = short_error(str(exc))
                log_line(
                    f"{url}: сбой потока ({reason}), пробую формат "
                    f"{attempt + 2} из {len(attempts)}"
                )
                emit(
                    (
                        "log",
                        f"{prefix}{reason} — пробую другой формат "
                        f"({attempt + 2} из {len(attempts)})",
                    )
                )

        downloaded = path
        start, end = settings["trim"]
        if start or end:
            path = self._trim(path, start, end, prefix)
        if settings["subtitle_lang"]:
            lang = settings["subtitle_lang"]
            status, used = self._save_subtitles(
                downloaded, path, lang, start, end, prefix
            )
            if status in ("none", "empty"):  # трека нет или он без текста
                if lang == "en":
                    self._report_en_subtitles(prefix, status)
                else:
                    status, used = self._english_subtitles(
                        url, options, downloaded, path, lang, start, end, prefix, status
                    )
            # Выбран русский, а текст оказался на другом языке — переводим.
            if status == "ok" and lang == "ru" and not used.startswith("ru"):
                self._translate_subtitles(path, prefix, used)
        self._remember_file(url, path, settings, out_dir)
        return path, False

    def _report_skip(self, path: Path, index: int, total: int) -> None:
        """Отметить в журнале и прогрессе, что ролик уже скачан."""
        prefix = progress_prefix(index, total)
        self.events.put(("log", f"{prefix}⏭ Уже скачано, пропускаю: {path.name}"))
        self.events.put(
            (
                "progress",
                overall_percent(index, total, 100),
                prefix + "Уже скачано, пропускаю",
            )
        )

    def _archived_file(self, url: str, settings: dict, out_dir: Path) -> Path | None:
        """Готовый файл из архива — без обращения к YouTube.

        Ключ включает режим/качество, обрезку и папку, поэтому при их смене
        записи нет.
        """
        key = archive_key(url, settings, out_dir)
        if not key:
            return None
        stored = load_archive().get(key)
        if not isinstance(stored, str):
            return None
        path = Path(stored)
        if path.suffix.lower() in expected_suffixes(settings) and path.is_file():
            return path
        return None

    def _remember_file(
        self, url: str, path: Path, settings: dict, out_dir: Path
    ) -> None:
        """Записать готовый файл в архив (ролик + обрезка + папка → файл)."""
        key = archive_key(url, settings, out_dir)
        if not key:
            return
        try:
            full = path.resolve()
        except OSError:
            full = path
        archive = load_archive()
        if archive.get(key) == str(full):
            return  # тот же файл — не переписываем архив
        archive[key] = str(full)
        save_archive(archive)

    def _trim(self, path: Path, start: int | None, end: int | None, prefix: str) -> Path:
        """Обрезать готовый файл по таймингу; возвращает путь фрагмента."""
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise RuntimeError("Не найден ffmpeg — обрезка невозможна.")

        target = path.with_name(f"{path.stem} [{trim_label(start, end)}]{path.suffix}")
        command = [ffmpeg, "-y", "-loglevel", "error"]
        if start:
            command += ["-ss", str(start)]
        command += ["-i", str(path)]
        if end:
            command += ["-t", str(end - (start or 0))]
        command += ["-c", "copy", str(target)]

        self.events.put(
            (
                "log",
                f"{prefix}Обрезаю: {format_timecode(start or 0)}"
                f" — {format_timecode(end) if end else 'конец'}",
            )
        )
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
        if result.returncode != 0 or not target.exists():
            raise RuntimeError(
                "ffmpeg не смог обрезать: " + (result.stderr or "").strip()[:300]
            )
        path.unlink(missing_ok=True)
        return target

    def _save_subtitles(
        self,
        downloaded: Path,
        final: Path,
        lang: str,
        start: int | None,
        end: int | None,
        prefix: str,
    ) -> str:
        """Сохранить .srt и .txt рядом с файлом.

        Возвращает (статус, код языка файла): «ok» — сохранено, «none» — файла
        нужного языка нет, «empty» — трек без текста (файлы удаляются),
        «range» — текст весь вне обрезки.
        """
        head = f"{downloaded.stem}."

        def code_of(item: Path) -> str:
            """«Ролик.en-US.vtt» -> «en-US»."""
            return item.name[len(head) :].rsplit(".", 1)[0]

        sources = [
            item
            for item in downloaded.parent.iterdir()
            if item.is_file()
            and item.suffix.lower() in (".srt", ".vtt")
            and item.name.startswith(head)
            and "." in item.name[len(head) :]  # «Ролик.srt» — уже готовый файл, не язык
        ]

        def base_of(code: str) -> str:
            """«en-US» -> «en»."""
            return code.split("-")[0].lower()

        def pick(base: str) -> Path | None:
            """Файл этого языка (варианты вроде ru-RU), .srt в приоритете."""
            found = [i for i in sources if base_of(code_of(i)) == base]
            return min(
                found,
                key=lambda i: (i.suffix.lower() != ".srt", i.name),
                default=None,
            )

        wanted = base_of(lang)
        source = pick(wanted) or pick("en")  # свой язык, иначе английский
        if source is None:  # только чужие языки — фолбэк решит вызывающий
            return "none", ""
        used = code_of(source)
        if base_of(used) != wanted:
            self.events.put(("log", f"{prefix}Субтитров ({lang}) нет — беру {used}"))
        text_cues = parse_srt(source.read_text(encoding="utf-8", errors="replace"))
        if not text_cues:
            # Пустой трек не нужен: убираем файлы этого языка, чтобы не лежал мусор.
            for item in sources:
                if code_of(item) == used:
                    item.unlink(missing_ok=True)
            return "empty", ""  # сообщение пишет вызывающий

        shift = start or 0
        limit = end if end is not None else float("inf")
        cues = [
            (max(begin, shift) - shift, min(finish, limit) - shift, body)
            for begin, finish, body in text_cues
            if finish > shift and begin < limit
        ]
        if not cues:
            self.events.put(("log", f"{prefix}В субтитрах нет текста в выбранном диапазоне"))
            return "range", used

        srt_path = final.with_suffix(".srt")
        write_subtitles(cues, srt_path, final.with_suffix(".txt"))
        for item in sources:
            if item.name != srt_path.name:
                item.unlink(missing_ok=True)
        self.events.put(
            ("log", f"{prefix}Субтитры: {srt_path.name}, {final.stem}.txt")
        )
        return "ok", used

    def _english_subtitles(
        self,
        url: str,
        options: dict,
        downloaded: Path,
        final: Path,
        lang: str,
        start: int | None,
        end: int | None,
        prefix: str,
        reason: str,
    ) -> tuple[str, str]:
        """Дозагрузить английские субтитры, если выбранного языка у ролика нет.

        Возвращает (статус, код языка) после второго прохода; при сбое — ("", "").
        """
        problem = "пустые" if reason == "empty" else "нет"
        self.events.put(
            ("log", f"{prefix}Субтитры ({lang}) {problem} — качаю английские")
        )
        sub_options = {
            "skip_download": True,
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "writesubtitles": True,
            "writeautomaticsub": True,
            "subtitleslangs": ["en"],
            "subtitlesformat": "srt/best",
            "outtmpl": options["outtmpl"],
            "logger": YtDlpLogger(),
        }
        for key in (
            "cookiefile",
            "cookiesfrombrowser",
            "js_runtimes",
            "remote_components",
            "ffmpeg_location",
            "windowsfilenames",
        ):
            if key in options:
                sub_options[key] = options[key]
        try:
            with yt_dlp.YoutubeDL(sub_options) as ydl:
                ydl.extract_info(url, download=True)
        except Exception as exc:
            log_line(f"английские субтитры {url}: {exc}")
            self.events.put(("log", f"{prefix}Субтитры (en) не скачались"))
            return "", ""
        status, used = self._save_subtitles(downloaded, final, "en", start, end, prefix)
        if status in ("none", "empty"):
            self._report_en_subtitles(prefix, status)
        return status, used

    def _translate_line(self, text: str) -> str:
        """Перевести строку основным сервисом; метод, чтобы самопроверка могла подменить."""
        return translate_text(text)

    def _translate_backup(self, text: str, source: str) -> str:
        """Перевести строку запасным сервисом (MyMemory); тоже подменяется в самопроверке."""
        return translate_text_mymemory(text, source)

    def _log_file(self, text: str) -> None:
        """Продублировать строку в run.log (самопроверка это отключает)."""
        log_line(text)

    def _translate_subtitles(self, path: Path, prefix: str, source: str) -> None:
        """Перевести сохранённые субтитры на русский (gtx, при сбое — MyMemory)."""
        srt_path = path.with_suffix(".srt")
        cues = parse_srt(srt_path.read_text(encoding="utf-8", errors="replace"))
        if not cues:
            return
        translated: list[tuple[float, float, str]] = []
        services: list[str] = []
        try:
            for chunk in subtitle_chunks(cues):
                parts, service = self._translate_chunk(chunk, source)
                if service not in services:
                    services.append(service)
                translated.extend(
                    (begin, finish, part or body)
                    for (begin, finish, body), part in zip(chunk, parts)
                )
                time.sleep(TRANSLATE_PAUSE)
        except Exception as exc:
            # Ничего не перезаписываем: английские субтитры остаются как есть.
            self._log_file(f"перевод субтитров: {type(exc).__name__}: {exc}")
            self.events.put(
                (
                    "log",
                    f"{prefix}Перевод недоступен ({translate_error_reason(exc)}) — "
                    "оставил английские субтитры",
                )
            )
            return
        write_subtitles(translated, srt_path, path.with_suffix(".txt"))
        self.events.put(
            (
                "log",
                f"{prefix}Машинный перевод ({' и '.join(services)}): "
                f"{srt_path.name}, {path.stem}.txt",
            )
        )

    def _translate_chunk(
        self, chunk: list[tuple[float, float, str]], source: str
    ) -> tuple[list[str], str]:
        """Перевести пачку; вернуть тексты и имя сработавшего сервиса."""
        texts = [body for _begin, _finish, body in chunk]
        try:
            parts = self._translate_line(TRANSLATE_SEPARATOR.join(texts)).split(
                TRANSLATE_SEPARATOR
            )
        except Exception as gtx_error:  # 429/таймаут — сразу запасной сервис
            translated: list[str] = []
            for text in texts:
                translated.append(self._backup_line(text, source, gtx_error))
                time.sleep(TRANSLATE_PAUSE)
            return translated, "MyMemory"
        if len(parts) == len(texts):
            return [part.strip() for part in parts], "Google"
        # gtx склеил строки: по одной, при повторном сбое — запасной сервис.
        translated: list[str] = []
        used_backup = False
        for text in texts:
            try:
                translated.append(self._translate_line(text).strip())
            except Exception as gtx_error:
                used_backup = True
                translated.append(self._backup_line(text, source, gtx_error))
            time.sleep(TRANSLATE_PAUSE)
        return translated, "MyMemory" if used_backup else "Google"

    def _backup_line(self, text: str, source: str, gtx_error: Exception) -> str:
        """Перевести строку запасным сервисом или объяснить, почему не вышло оба."""
        try:
            return self._translate_backup(text, source).strip()
        except Exception as backup_error:
            raise RuntimeError(
                f"Google: {translate_error_reason(gtx_error)}; "
                f"MyMemory: {translate_error_reason(backup_error)}"
            ) from backup_error

    def _report_en_subtitles(self, prefix: str, status: str) -> None:
        """«Субтитры (en) не найдены/пустые» — после основного или второго прохода."""
        problem = "пустые" if status == "empty" else "не найдены"
        self.events.put(("log", f"{prefix}Субтитры (en) {problem}"))

    def _reset_download_button(self) -> None:
        self.download_button.configure(state="normal", text="Скачать")
        self.cancel_button.configure(state="disabled")

    def _update_retry_button(self) -> None:
        """«Повторить ошибки (N)» активна, только когда есть упавшие ссылки."""
        count = len(self.failed_links)
        self.retry_button.configure(
            state="normal" if count else "disabled",
            text=f"Повторить ошибки ({count})" if count else "Повторить ошибки",
        )

    def _finish_run(
        self,
        finished: int,
        total: int,
        skipped: int,
        errors: list[tuple[str, str]],
        cancelled: bool,
    ) -> None:
        self._reset_download_button()
        self.failed_links = [url for url, _message in errors]
        self._update_retry_button()
        self.progress.configure(
            value=0 if cancelled else (100 * finished / total if total else 0)
        )
        if cancelled:
            self.set_status("Отменено")
            self.append_log("— Отменено")
            return
        downloaded = finished - skipped
        counts = f"{downloaded} из {total}" if total else "0"
        note = f", пропущено {skipped}" if skipped else ""
        if errors:
            self.set_status(f"Готово: {counts}{note}, ошибок: {len(errors)}", "err")
            self.append_log(f"✗ Ошибок: {len(errors)}")
        else:
            status = (
                "Готово"
                if total == 1 and not skipped
                else f"Готово: {counts}{note}"
            )
            self.set_status(status, "ok")
            self.append_log("✓ Все загрузки завершены" if total > 1 else "✓ Готово")
        if skipped:
            self.append_log(f"⏭ Пропущено уже скачанных: {skipped}")
        if errors and total <= 1:
            messagebox.showerror("Не удалось скачать", errors[0][1][:1200])
        self.notify_finished()

    def _finish_engine(self, ok: bool, message: str) -> None:
        self.update_button.configure(state="normal", text="Обновить движок")
        tail = "\n".join(line.strip() for line in message.splitlines() if line.strip())
        if tail:
            self.append_log(tail)
        if ok:
            self.set_status("yt-dlp обновлён — перезапустите программу", "ok")
            self.append_log("✓ Движок обновлён. Перезапустите программу, чтобы применить.")
        else:
            self.set_status("Не удалось обновить yt-dlp", "err")
            self.append_log("✗ Обновление не удалось — подробности выше")

    def notify_finished(self) -> None:
        """Звук, мигание в панели задач и окно на передний план."""
        self.bell()
        flash_taskbar(self)
        if self.state() == "iconic":
            self.deiconify()
        self.lift()

    # --- события из фонового потока ---
    def _poll_events(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]
                if kind == "progress":
                    _, percent, text = event
                    self.progress.configure(value=max(0.0, min(100.0, percent)))
                    self.set_status(text)
                elif kind == "log":
                    self.append_log(event[1])
                elif kind == "notice":
                    self.append_log(event[1])
                    if not self._busy():  # загрузка важнее: не перебиваем прогресс
                        self.set_status("Есть новая версия yt-dlp")
                elif kind == "finished":
                    self._finish_run(*event[1:])
                elif kind == "formats":
                    self.probed_url = event[1]
                    self._apply_quality_labels(event[2])
                elif kind == "probe_error":
                    first = (event[1] or "?").splitlines()[0]
                    self.append_log(f"✗ Форматы не получены: {first}")
                    self.set_status("Не удалось узнать форматы — оставлен прежний список")
                elif kind == "engine":
                    self._finish_engine(bool(event[1]), event[2])
        except queue.Empty:
            pass
        self.after(100, self._poll_events)


# Офлайн-самопроверка: `youtube_downloader.py --self-test`. Сеть не используется.
# Окно не создаётся: методы субтитров берут из App только журнал.
class _SelfTestApp(App):
    """App без tkinter: те же методы, но вместо окна только очередь журнала."""

    def __init__(self) -> None:
        self.events: queue.Queue = queue.Queue()

    def _log_file(self, text: str) -> None:
        """В самопроверке рабочий run.log не трогаем."""
        pass


def _expect(condition: bool, message: str) -> None:
    """Провалить проверку с понятным сообщением."""
    if not condition:
        raise AssertionError(message)


@contextmanager
def _self_test_dir(files: dict[str, str]):
    """Временная папка с «Ролик.mp4» и субтитрами «Ролик.<имя>»."""
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        media = tmp / "Ролик.mp4"
        media.write_bytes(b"")
        for name, text in files.items():
            (tmp / f"Ролик.{name}").write_text(text, encoding="utf-8")
        yield tmp, media


def _self_test_log(app: _SelfTestApp) -> list[str]:
    """Забрать из очереди только строки журнала."""
    lines: list[str] = []
    while not app.events.empty():
        event = app.events.get()
        if event[0] == "log":
            lines.append(event[1])
    return lines


def _check_parse_timecode() -> None:
    _expect(parse_timecode("01:02:03") == 3723, "01:02:03 != 3723")
    _expect(parse_timecode(" 00:00:00 ") == 0, "нули с пробелами")
    _expect(parse_timecode("") is None, "пустая строка -> None")
    _expect(parse_timecode("   ") is None, "пробелы -> None")
    for bad in ("12:60", "00:60:00", "1:2:3", "abc", "00:00:60"):
        try:
            parse_timecode(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} должен давать ValueError")


def _check_parse_srt() -> None:
    srt = (
        "1\n00:00:01,000 --> 00:00:02,500\n<b>Привет</b> &amp; пока\nвторая строка\n\n"
        "2\n00:00:02,500 --> 00:00:03,000\nПривет & пока вторая строка\n\n"
        "3\n00:00:04,000 --> 00:00:05,000\n\n"
        "мусор без таймкода\n"
    )
    cues = parse_srt(srt)
    _expect(len(cues) == 1, f"ожидалась 1 реплика, а не {len(cues)}")
    start, end, body = cues[0]
    _expect(abs(start - 1.0) < 1e-6 and abs(end - 2.5) < 1e-6, "тайминги")
    _expect(body == "Привет & пока вторая строка", f"текст: {body!r}")
    vtt = parse_srt("WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nvtt &amp;text\n")
    _expect(len(vtt) == 1 and vtt[0][2] == "vtt &text", "webvtt")


def _check_chunks() -> None:
    cues = [(float(i), float(i) + 1, "x" * 100) for i in range(80)]
    chunks = subtitle_chunks(cues)
    _expect(sum(len(chunk) for chunk in chunks) == len(cues), "потеряны реплики")
    _expect(all(chunks), "пустая пачка")
    _expect(all(len(chunk) <= TRANSLATE_BATCH_CUES for chunk in chunks), "лимит реплик")
    _expect(
        all(sum(len(cue[2]) for cue in chunk) <= TRANSLATE_BATCH_CHARS for chunk in chunks),
        "лимит символов",
    )
    _expect(subtitle_chunks([]) == [], "пустой вход")
    long_cue = [(0.0, 1.0, "y" * (TRANSLATE_BATCH_CHARS + 10))]
    _expect(len(subtitle_chunks(long_cue)) == 1, "длинная реплика — своя пачка")


def _check_playlist_urls() -> None:
    cases = [
        ("https://youtu.be/rclfoBv_uE4?list=RDrclfoBv_uE4", False),
        ("https://www.youtube.com/watch?v=rclfoBv_uE4&list=RDMMabc", False),
        ("https://youtu.be/rclfoBv_uE4", False),
        ("https://www.youtube.com/watch?v=rclfoBv_uE4", False),
        ("https://www.youtube.com/shorts/rclfoBv_uE4", False),
        ("https://www.youtube.com/live/rclfoBv_uE4", False),
        ("https://www.youtube.com/watch?v=rclfoBv_uE4&list=PL123", True),
        ("https://www.youtube.com/playlist?list=PL123", True),
        ("https://www.youtube.com/playlist?list=RDabc", True),
        ("https://www.youtube.com/@channel", True),
        ("https://example.com/watch?v=x&list=RD1", False),
    ]
    for url, want in cases:
        got = is_playlist_url(url)
        _expect(got == want, f"{url}: {got}, ждали {want}")
    ids = [
        ("https://www.youtube.com/watch?v=rclfoBv_uE4", "rclfoBv_uE4"),
        ("https://youtu.be/rclfoBv_uE4?t=10", "rclfoBv_uE4"),
        ("https://youtu.be/rclfoBv_uE4?list=RDrclfoBv_uE4", "rclfoBv_uE4"),
        ("https://www.youtube.com/shorts/rclfoBv_uE4", "rclfoBv_uE4"),
        ("https://www.youtube.com/live/rclfoBv_uE4", "rclfoBv_uE4"),
        ("https://www.youtube.com/embed/rclfoBv_uE4", "rclfoBv_uE4"),
        ("https://www.youtube.com/playlist?list=PL123", ""),
        ("https://example.com/watch?v=rclfoBv_uE4", ""),
    ]
    for url, want in ids:
        got = video_url(url)
        _expect(got == want, f"video_url({url}) = {got!r}, ждали {want!r}")


def _check_subtitle_choice() -> None:
    app = _SelfTestApp()
    srt_ru = "1\n00:00:01,000 --> 00:00:02,000\nрусский текст\n"
    srt_en = "1\n00:00:01,000 --> 00:00:02,000\nenglish text\n"
    cases = [
        ({"ru.srt": srt_ru, "en.srt": srt_en}, "ru", "ok", "ru", "русский текст"),
        ({"en-US.vtt": "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nhi\n"}, "ru", "ok", "en-US", "hi"),
        ({"de.srt": srt_en}, "ru", "none", "", ""),
        ({"ru.vtt": "WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nvtt\n", "ru-RU.srt": srt_ru}, "ru", "ok", "ru-RU", "русский текст"),
        ({"srt": srt_ru}, "ru", "none", "", ""),  # готовый «Ролик.srt» — не язык
    ]
    for files, lang, want_status, want_used, want_text in cases:
        with _self_test_dir(files) as (tmp, media):
            status, used = app._save_subtitles(media, media, lang, None, None, "")
            label = ", ".join(files)
            _expect(
                (status, used) == (want_status, want_used),
                f"{label}: ({status}, {used})",
            )
            srt_path = media.with_suffix(".srt")
            if want_text:
                _expect(want_text in srt_path.read_text(encoding="utf-8"), f"{label}: текст")
            leftovers = sorted(p.name for p in tmp.iterdir())
            if want_status == "ok":
                _expect(
                    leftovers == ["Ролик.mp4", "Ролик.srt", "Ролик.txt"],
                    f"{label}: в папке {leftovers}",
                )
            _self_test_log(app)


def _check_empty_subtitles() -> None:
    app = _SelfTestApp()
    with _self_test_dir({"ru.srt": "", "ru.vtt": "WEBVTT\n\n"}) as (tmp, media):
        status, used = app._save_subtitles(media, media, "ru", None, None, "")
        _expect((status, used) == ("empty", ""), f"пустые: ({status}, {used})")
        _expect(
            sorted(p.name for p in tmp.iterdir()) == ["Ролик.mp4"],
            "пустые файлы не удалены",
        )
    with _self_test_dir({"ru.srt": "1\n00:00:01,000 --> 00:00:02,000\nтекст\n"}) as (
        tmp,
        media,
    ):
        status, used = app._save_subtitles(media, media, "ru", 3600, None, "")
        _expect((status, used) == ("range", "ru"), f"диапазон: ({status}, {used})")
        _expect((tmp / "Ролик.ru.srt").is_file(), "файл вне диапазона удалён")
        _expect(
            any("нет текста в выбранном диапазоне" in line for line in _self_test_log(app)),
            "нет сообщения о диапазоне",
        )


def _check_translation() -> None:
    app = _SelfTestApp()
    cues = [(i * 2.0, i * 2.0 + 1.5, f"line {i} " + "word " * 10) for i in range(60)]
    small = cues[:5]

    def run(gtx, backup=None, cues_list=None):
        items = cues_list or cues
        with _self_test_dir({}) as (_tmp, media):
            write_subtitles(items, media.with_suffix(".srt"), media.with_suffix(".txt"))
            calls: list[str] = []

            def gtx_line(text: str) -> str:
                calls.append(text)
                return gtx(text)

            def backup_line(text: str, source: str) -> str:
                if backup is None:
                    raise urllib.error.URLError("MyMemory недоступен")
                return backup(text, source)

            original_gtx, original_backup = app._translate_line, app._translate_backup
            app._translate_line = gtx_line
            app._translate_backup = backup_line
            try:
                app._translate_subtitles(media, "", "en")
            finally:
                app._translate_line = original_gtx
                app._translate_backup = original_backup
            return (
                calls,
                media.with_suffix(".srt").read_text(encoding="utf-8"),
                _self_test_log(app),
            )

    calls, srt, log = run(lambda text: text.replace("word", "слово"))
    _expect(1 < len(calls) < len(cues), f"нет батчинга: {len(calls)} запросов")
    _expect("слово" in srt and "word" not in srt, "текст не переведён")
    _expect(any("Машинный перевод (Google)" in line for line in log), f"журнал: {log}")

    def merged(_text: str) -> str:
        return "одна строка"

    _, srt, _ = run(merged, cues_list=small)
    _expect("одна строка" in srt, "нет перевода по одной строке")

    def gtx_429(_text: str) -> str:
        raise urllib.error.HTTPError("u", 429, "Too Many", {}, None)

    def mymemory(text: str, source: str) -> str:
        return "ml " + text

    calls, srt, log = run(gtx_429, mymemory, small)
    _expect("ml line 0" in srt and "ml line 4" in srt, "запасной сервис не сработал")
    _expect(any("Машинный перевод (MyMemory)" in line for line in log), f"журнал: {log}")

    def gtx_breaks_late(text: str) -> str:
        if "line 55" in text:
            raise urllib.error.URLError("обрыв")
        return text.replace("word", "слово")

    _, srt, log = run(gtx_breaks_late, mymemory)
    _expect(any("Google и MyMemory" in line for line in log), f"журнал: {log}")
    _expect("ml line 55" in srt and "ml line 59" in srt, "поздняя пачка не переведена")

    _, srt, log = run(gtx_429, None, small)
    _expect("word" in srt, "файл изменён при отказе обоих сервисов")
    _expect(
        any(
            "Перевод недоступен (Google: HTTP 429; MyMemory: нет связи с сервисом)"
            in line
            for line in log
        ),
        f"журнал: {log}",
    )

    def offline(_text: str) -> str:
        raise urllib.error.URLError("нет сети")

    _, srt, log = run(offline, None)
    _expect("word" in srt, "файл изменён при сбое сервиса")
    _expect(
        sum("Перевод недоступен" in line for line in log) == 1,
        f"сообщений о сбое: {log}",
    )


def _check_format_fallback() -> None:
    video = format_attempts("video", "1080p")
    _expect(len(video) == 3, f"форматов: {len(video)}")
    _expect("[ext=mp4]" in video[0], "основной без mp4")
    _expect("[ext=mp4]" not in video[1] and "height<=1080" in video[1], "запасной 1")
    _expect(video[2] == "b[height<=1080]/b", f"запасной 2: {video[2]}")
    best = format_attempts("video", "Лучшее")
    _expect(len(best) == 3 and "bv*[ext=mp4]+ba[ext=m4a]" in best[0], "лучшее")
    audio = format_attempts("audio", "1080p")
    _expect(audio[0] == "ba/b" and len(audio) == 3, f"аудио: {audio}")
    _expect(
        should_retry_format(
            "ERROR: unable to download video data: HTTP Error 403: Forbidden"
        ),
        "403 не пойман",
    )
    _expect(should_retry_format("Requested format is not available"), "формат")
    _expect(not should_retry_format("ERROR: Private video"), "лишний повтор")
    _expect(not should_retry_format("ERROR: HTTP Error 404: Not Found"), "404")


def _check_js_runtimes() -> None:
    runtimes = detect_js_runtimes()
    for name, path, version in runtimes:
        _expect(name in JS_RUNTIME_BINARIES, f"неизвестный runtime: {name}")
        _expect(Path(path).is_file(), f"нет файла: {path}")
        _expect(bool(version), f"нет версии: {name}")
    options: dict = {}
    apply_js_runtimes(options)
    if runtimes:
        _expect(
            list(options.get("js_runtimes", {})) == [name for name, _, _ in runtimes],
            f"js_runtimes: {options.get('js_runtimes')}",
        )
        _expect(
            options.get("remote_components") == ["ejs:github"],
            "нет remote_components",
        )
    else:
        _expect("js_runtimes" not in options, "лишние js_runtimes без runtime")


def _check_archive_skip() -> None:
    global ARCHIVE_PATH
    app = _SelfTestApp()
    settings = {
        "mode": "video",
        "video_quality": "1080p",
        "audio_format": "",
        "audio_bitrate": "",
        "trim": (None, None),
    }
    with _self_test_dir({}) as (tmp, media):
        old = ARCHIVE_PATH
        ARCHIVE_PATH = tmp / "archive.json"
        try:
            _expect(archive_profile(settings) == "video-1080", archive_profile(settings))
            audio_320 = dict(
                settings, mode="audio", audio_format="mp3", audio_bitrate="320 kbps"
            )
            audio_192 = dict(audio_320, audio_bitrate="192 kbps")
            flac = dict(settings, mode="audio", audio_format="flac", audio_bitrate="")
            _expect(archive_profile(audio_320) == "audio-mp3-320", archive_profile(audio_320))
            _expect(archive_profile(flac) == "audio-flac", archive_profile(flac))
            _expect(
                archive_profile(dict(settings, video_quality="Лучшее")) == "video-best",
                "video-best",
            )
            app._remember_file("https://youtu.be/abc12345678", media, settings, tmp)
            _expect(ARCHIVE_PATH.is_file(), "архив не создан")
            for url in (
                "https://www.youtube.com/watch?v=abc12345678",
                "https://youtu.be/abc12345678?list=RDabc12345678",
                "https://youtu.be/abc12345678?t=30",
            ):
                found = app._archived_file(url, settings, tmp)
                _expect(found == media.resolve(), f"нет пропуска для {url}: {found}")
            _expect(
                app._archived_file("https://youtu.be/other123456", settings, tmp)
                is None,
                "чужой ролик пропущен",
            )
            for label, other in (
                ("другое качество", dict(settings, video_quality="720p")),
                ("Лучшее", dict(settings, video_quality="Лучшее")),
                ("другой режим", audio_192),
            ):
                _expect(
                    app._archived_file("https://youtu.be/abc12345678", other, tmp) is None,
                    f"{label} пропущено",
                )
            audio_media = tmp / "Ролик.mp3"
            audio_media.write_bytes(b"")
            app._remember_file("https://youtu.be/abc12345678", audio_media, audio_320, tmp)
            _expect(
                app._archived_file("https://youtu.be/abc12345678", audio_320, tmp)
                == audio_media.resolve(),
                "аудио 320 не пропущено",
            )
            _expect(
                app._archived_file("https://youtu.be/abc12345678", audio_192, tmp) is None,
                "другой битрейт пропущен",
            )
            _expect(
                app._archived_file("https://youtu.be/abc12345678", flac, tmp) is None,
                "flac пропущен",
            )
            _expect(
                app._archived_file("https://youtu.be/abc12345678", settings, tmp)
                == media.resolve(),
                "видео 1080 пропало после записи аудио",
            )
            media.unlink()
            _expect(
                app._archived_file("https://youtu.be/abc12345678", settings, tmp)
                is None,
                "пропуск удалённого файла",
            )
        finally:
            ARCHIVE_PATH = old


def _check_playlist_range() -> None:
    _expect(parse_playlist_number("", "с") is None, "пусто")
    _expect(parse_playlist_number(" 3 ", "с") == 3, "3")
    for bad in ("0", "-2", "abc", "2.5", "+5"):
        try:
            parse_playlist_number(bad, "с")
        except ValueError:
            pass
        else:
            raise AssertionError(f"принято: {bad!r}")
    _expect(
        saved_playlist_number({"playlist_from": "12"}, "playlist_from") == "12",
        "сохранено",
    )
    _expect(
        saved_playlist_number({"playlist_from": "0"}, "playlist_from") == "",
        "ноль",
    )
    cases = [
        ((336, None, None), (1, 336)),
        ((336, 10, 20), (10, 20)),
        ((336, None, 5), (1, 5)),
        ((336, 300, None), (300, 336)),
        ((336, 300, 400), (300, 336)),
        ((336, 400, None), (400, 336)),
    ]
    for args, want in cases:
        got = playlist_slice(*args)
        _expect(got == want, f"playlist_slice{args} = {got}, ждали {want}")


def _check_queue_state() -> None:
    global QUEUE_PATH
    with tempfile.TemporaryDirectory() as raw:
        tmp = Path(raw)
        old = QUEUE_PATH
        QUEUE_PATH = tmp / "queue.json"
        old_log = globals()["log_line"]
        try:
            _expect(load_queue() == {"pending": [], "failed": []}, "нет файла")
            save_queue(["https://youtu.be/a"], ["https://youtu.be/b"])
            _expect(QUEUE_PATH.is_file(), "файл не создан")
            _expect(
                load_queue()
                == {"pending": ["https://youtu.be/a"], "failed": ["https://youtu.be/b"]},
                "чтение",
            )
            QUEUE_PATH.write_text("не json", encoding="utf-8")
            _expect(load_queue() == {"pending": [], "failed": []}, "битый файл")
            save_queue([], [])
            _expect(not QUEUE_PATH.exists(), "пустой файл не удалён")

            urls = [
                "https://youtu.be/aaaaaaaaaaa",
                "https://youtu.be/bbbbbbbbbbb",
                "https://youtu.be/ccccccccccc",
            ]
            settings = {
                "mode": "video",
                "video_quality": "1080p",
                "audio_format": "",
                "audio_bitrate": "",
                "trim": (None, None),
                "playlist_from": None,
                "playlist_to": None,
                "subtitle_lang": "",
                "summary": "видео MP4, 1080p",
            }
            app = _SelfTestApp()
            app.cancel_event = threading.Event()

            def fake_download(url, *_args, **_kwargs):
                if url == urls[1]:
                    app.cancel_event.set()
                    raise DownloadCancelled("Загрузка отменена")
                raise RuntimeError("ERROR: Private video")

            globals()["log_line"] = lambda text: None
            app._download_one = fake_download
            app._download_worker(urls, settings, tmp)
            state = load_queue()
            _expect(state["failed"] == [urls[0]], f"ошибки: {state}")
            _expect(state["pending"] == urls[1:], f"очередь: {state}")
        finally:
            globals()["log_line"] = old_log
            QUEUE_PATH = old


def _check_mymemory_limits() -> None:
    _expect(split_mymemory_text("") == [], "пустой текст")
    _expect(split_mymemory_text("Hello world") == ["Hello world"], "короткий текст")
    long_text = "word " * 200
    pieces = split_mymemory_text(long_text)
    _expect(len(pieces) > 1, f"не разбит: кусков {len(pieces)}")
    _expect(
        all(len(piece.encode("utf-8")) <= MYMEMORY_MAX_BYTES for piece in pieces),
        "кусок больше 500 байт",
    )
    _expect(" ".join(pieces).split() == long_text.split(), "слова потеряны")
    cyr = "Привет мир „ёлка“ — тест! " * 30
    cyr_pieces = split_mymemory_text(cyr)
    _expect(
        all(len(p.encode("utf-8")) <= MYMEMORY_MAX_BYTES for p in cyr_pieces),
        "кириллица: кусок больше 500 байт",
    )
    _expect(
        parse_mymemory_response(
            {
                "responseStatus": 200,
                "quotaFinished": False,
                "responseData": {"translatedText": "Ciao &amp; ciao"},
            }
        )
        == "Ciao & ciao",
        "обычный ответ",
    )
    for bad, want in (
        (
            {
                "responseStatus": 200,
                "quotaFinished": True,
                "responseData": {"translatedText": "quota"},
            },
            "дневной лимит исчерпан",
        ),
        (
            {
                "responseStatus": 200,
                "responseData": {
                    "translatedText": "MYMEMORY WARNING: YOU USED ALL AVAILABLE FREE TRANSLATIONS FOR TODAY"
                },
            },
            "дневной лимит исчерпан",
        ),
        (
            {"responseStatus": 403, "responseDetails": "bad langpair"},
            "bad langpair",
        ),
        ({"responseStatus": 200, "responseData": {"translatedText": ""}}, "пустой ответ"),
    ):
        try:
            parse_mymemory_response(bad)
        except RuntimeError as exc:
            _expect(str(exc) == want, f"{bad}: {exc}")
        else:
            raise AssertionError(f"принят плохой ответ: {bad}")


def _check_translate_errors() -> None:
    http = urllib.error.HTTPError("u", 429, "Too Many", {}, None)
    _expect(translate_error_reason(http) == "HTTP 429", "429")
    _expect(
        translate_error_reason(urllib.error.URLError("нет")) == "нет связи с сервисом",
        "сеть",
    )
    _expect(translate_error_reason(ValueError("x")) == "ValueError", "прочее")


def run_self_test() -> int:
    """Офлайн-проверки логики программы. 0 — всё хорошо, 1 — есть провал."""
    try:
        sys.stdout.reconfigure(errors="replace")  # консоль Windows и кириллица
    except Exception:
        pass
    checks = [
        ("parse_timecode", _check_parse_timecode),
        ("parse_srt", _check_parse_srt),
        ("subtitle_chunks", _check_chunks),
        ("ссылки: плейлист или ролик", _check_playlist_urls),
        ("выбор языка субтитров", _check_subtitle_choice),
        ("удаление пустых файлов", _check_empty_subtitles),
        ("батчинг перевода", _check_translation),
        ("причины сбоя перевода", _check_translate_errors),
        ("повтор при HTTP 403", _check_format_fallback),
        ("JS runtime для YouTube", _check_js_runtimes),
        ("пропуск по archive.json", _check_archive_skip),
        ("диапазон плейлиста", _check_playlist_range),
        ("очередь и ошибки", _check_queue_state),
        ("лимиты MyMemory", _check_mymemory_limits),
    ]
    failed = 0
    for name, check in checks:
        try:
            check()
        except AssertionError as exc:
            failed += 1
            print(f"[FAIL] {name}: {exc}")
        except Exception as exc:  # неожиданный сбой — тоже провал
            failed += 1
            print(f"[FAIL] {name}: {type(exc).__name__}: {exc}")
        else:
            print(f"[ok] {name}")
    total = len(checks)
    print(f"{'OK' if not failed else 'ПРОВАЛ'}: {total - failed} из {total}")
    return 1 if failed else 0


def main() -> None:
    log_line("=== запуск ===")
    log_line(
        f"{'exe' if FROZEN else 'исходник'} | папка: {APP_DIR} | "
        f"yt-dlp {yt_dlp.version.__version__} | python {sys.version.split()[0]} | "
        f"движок: {'engine' if ENGINE_USED else 'встроенный'}"
    )
    if ENGINE_ERROR:
        log_line(f"движок из engine не загрузился, работаю на встроенном: {ENGINE_ERROR}")

    def log_exception(exc_type, exc, tb) -> None:
        text = "".join(traceback.format_exception(exc_type, exc, tb)).strip()
        log_line("необработанная ошибка:\n" + text)

    sys.excepthook = log_exception
    app = App()
    app.report_callback_exception = log_exception
    app.mainloop()
    log_line("=== окно закрыто ===")


if __name__ == "__main__":
    if "--self-test" in sys.argv[1:]:
        raise SystemExit(run_self_test())
    main()
