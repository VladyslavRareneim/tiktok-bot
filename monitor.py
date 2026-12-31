#!/usr/bin/env python3
"""Надійний моніторинг нових відео TikTok @Tenderlybaemusic із сповіщеннями в Telegram.

УВАГА: жодні секрети не зберігаються в коді, state.json або логах.
BOT_TOKEN і CHAT_ID читаються виключно зі змінних середовища (os.getenv).
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

import requests

# Канонічний нікнейм у посиланні та в нижньому регістрі для запитів до джерел
DISPLAY_HANDLE = "Tenderlybaemusic"
FETCH_HANDLE = "tenderlybaemusic"

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"
ENV_FILE = BASE_DIR / ".env"
KYIV_TZ = ZoneInfo("Europe/Kyiv")

SCHEMA_VERSION = 1
MAX_SEEN_IDS = 200
MAX_DESC_LEN = 800
MAX_TG_TEXT_LEN = 3900

RETRY_DELAY_SEC = 4.0
YTDLP_TIMEOUT_SEC = 25
YTDLP_SOCKET_TIMEOUT_SEC = 15
HTTP_TIMEOUT_SEC = 18
TELEGRAM_TIMEOUT_SEC = 15
TELEGRAM_MAX_ATTEMPTS = 3
TELEGRAM_RETRY_DELAY_SEC = 3.0

ALERT_THRESHOLD = 3
ALERT_REMINDER_SEC = 6 * 3600
DEGRADED_THRESHOLD_SEC = 12 * 3600
HEARTBEAT_HOUR_KYIV = 20

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

VIDEO_ID_RE = re.compile(r"^\d{10,25}$")
VIDEO_PATH_ID_RE = re.compile(r"/video/(\d{10,25})")
FRONTITY_RE = re.compile(
    r'<script[^>]*id="__FRONTITY_CONNECT_STATE__"[^>]*>(.*?)</script>',
    re.S | re.I,
)


class SourceError(Exception):
    """Контрольована помилка джерела без секретів і зайвих даних у тексті."""


@dataclass(frozen=True)
class SourceSpec:
    name: str
    fetcher: Callable[[], list[dict[str, Any]]]


def configure_stdout() -> None:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        reconfigure(encoding="utf-8", errors="replace")


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    print(f"[{ts}] {msg}", flush=True)


def load_local_env(env_path: Path = ENV_FILE) -> None:
    """Підхоплює .env лише для локального запуску, не перезаписуючи змінні оточення."""
    if not env_path.is_file():
        return
    try:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and value:
                os.environ.setdefault(key, value)
    except OSError:
        # Не друкуємо шлях або вміст файлу
        log("Попередження: не вдалося прочитати локальний .env")


def get_telegram_credentials() -> tuple[str | None, str | None]:
    """Читає BOT_TOKEN і CHAT_ID виключно зі змінних середовища."""
    token = (os.getenv("BOT_TOKEN") or "").strip()
    chat_id = (os.getenv("CHAT_ID") or "").strip()
    if not token or not chat_id:
        return None, None
    return token, chat_id


def ts_from_video_id(video_id: str) -> int:
    """Витягує час створення з числового ID TikTok (верхні 32 біти)."""
    if not VIDEO_ID_RE.match(video_id):
        return 0
    try:
        ts = int(video_id) >> 32
    except ValueError:
        return 0
    # Адекватний діапазон дат (2015–2040)
    if 1_420_070_400 <= ts <= 2_208_988_800:
        return ts
    return 0


def parse_pubdate(raw_date: str | None) -> int:
    if not raw_date:
        return 0
    try:
        dt = parsedate_to_datetime(raw_date.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except (TypeError, ValueError, OverflowError):
        return 0


def clean_description(raw_text: Any) -> str:
    if not raw_text:
        return ""
    text = html.unescape(str(raw_text))
    text = re.sub(r"\r\n?", "\n", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def truncate_text(text: str, max_len: int = MAX_DESC_LEN) -> str:
    if len(text) <= max_len:
        return text
    cut = text[: max_len - 1].rstrip()
    return f"{cut}…"


def normalize_video(
    video_id: Any,
    desc: Any = "",
    fallback_ts: int = 0,
) -> dict[str, Any] | None:
    vid = str(video_id or "").strip()
    if not VIDEO_ID_RE.match(vid):
        return None
    # Використовуємо ts з ID для повної узгодженості між усіма джерелами
    ts = ts_from_video_id(vid)
    if ts <= 0 and fallback_ts and int(fallback_ts) > 0:
        ts = int(fallback_ts)
    return {
        "id": vid,
        "timestamp": ts,
        "desc": clean_description(desc),
    }


def deduplicate_videos(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    for item in items:
        vid = item["id"]
        existing = by_id.get(vid)
        if existing is None:
            by_id[vid] = item
            continue
        if len(item["desc"]) > len(existing["desc"]):
            existing["desc"] = item["desc"]
        if existing["timestamp"] <= 0 and item["timestamp"] > 0:
            existing["timestamp"] = item["timestamp"]
    result = list(by_id.values())
    result.sort(key=lambda v: (v["timestamp"], int(v["id"])), reverse=True)
    return result


def extract_video_id_from_text(*candidates: str | None) -> str:
    for candidate in candidates:
        if not candidate:
            continue
        s = candidate.strip()
        if VIDEO_ID_RE.match(s):
            return s
        match = VIDEO_PATH_ID_RE.search(s)
        if match:
            return match.group(1)
    return ""


def parse_ytdlp_json(raw_json: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise SourceError("битий JSON") from exc

    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise SourceError("неочікуваний формат JSON")

    videos: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_ts = entry.get("timestamp")
        try:
            fallback_ts = int(raw_ts) if raw_ts is not None else 0
        except (TypeError, ValueError):
            fallback_ts = 0
        desc = entry.get("description") or entry.get("title") or ""
        normalized = normalize_video(entry.get("id"), desc, fallback_ts)
        if normalized is not None:
            videos.append(normalized)

    videos = deduplicate_videos(videos)
    if not videos:
        raise SourceError("порожній список відео")
    return videos


def parse_embed_html(raw_html: str) -> list[dict[str, Any]]:
    match = FRONTITY_RE.search(raw_html)
    if not match:
        raise SourceError("не знайдено дані embed-сторінки")
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise SourceError("битий JSON в embed-сторінці") from exc

    data_map = payload.get("source", {}).get("data", {})
    if not isinstance(data_map, dict):
        raise SourceError("неочікувана структура embed-сторінки")

    video_list: list[Any] | None = None
    for value in data_map.values():
        if isinstance(value, dict) and isinstance(value.get("videoList"), list):
            video_list = value["videoList"]
            break

    if video_list is None:
        raise SourceError("відсутній videoList")

    videos: list[dict[str, Any]] = []
    for item in video_list:
        if not isinstance(item, dict):
            continue
        author = str(item.get("authorUniqueId") or "").strip().lower()
        if author and author != FETCH_HANDLE:
            continue
        normalized = normalize_video(item.get("id"), item.get("desc") or "")
        if normalized is not None:
            videos.append(normalized)

    videos = deduplicate_videos(videos)
    if not videos:
        raise SourceError("порожній список відео")
    return videos


def parse_rss_xml(raw_bytes: bytes) -> list[dict[str, Any]]:
    try:
        root = ET.fromstring(raw_bytes)
    except ET.ParseError as exc:
        raise SourceError("битий XML/RSS") from exc

    items = root.findall(".//item")
    if not items:
        raise SourceError("порожній RSS-фід")

    videos: list[dict[str, Any]] = []
    for item in items:
        vid = extract_video_id_from_text(
            item.findtext("guid"),
            item.findtext("link"),
        )
        if not vid:
            continue
        title = item.findtext("title") or ""
        pub_ts = parse_pubdate(item.findtext("pubDate"))
        normalized = normalize_video(vid, title, pub_ts)
        if normalized is not None:
            videos.append(normalized)

    videos = deduplicate_videos(videos)
    if not videos:
        raise SourceError("порожній список відео")
    return videos


def http_get(url: str, timeout: int = HTTP_TIMEOUT_SEC) -> requests.Response:
    try:
        resp = requests.get(url, headers=REQUEST_HEADERS, timeout=timeout)
    except requests.Timeout as exc:
        raise SourceError("таймаут") from exc
    except requests.RequestException as exc:
        raise SourceError(f"помилка мережі ({type(exc).__name__})") from exc

    if resp.status_code != 200:
        raise SourceError(f"HTTP {resp.status_code}")

    header_str = " ".join(f"{k}:{v}" for k, v in resp.headers.items()).lower()
    if "cf-mitigated" in header_str or "just a moment..." in resp.text[:800].lower():
        raise SourceError("перевірка Cloudflare")
    return resp


def fetch_ytdlp() -> list[dict[str, Any]]:
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--flat-playlist",
        "--playlist-end",
        "15",
        "-J",
        "--no-warnings",
        "--socket-timeout",
        str(YTDLP_SOCKET_TIMEOUT_SEC),
        f"https://www.tiktok.com/@{FETCH_HANDLE}",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=YTDLP_TIMEOUT_SEC,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        raise SourceError("таймаут") from exc
    except OSError as exc:
        raise SourceError(f"помилка запуску ({type(exc).__name__})") from exc

    if proc.returncode != 0:
        err_l = (proc.stderr or "").lower()
        if "timed out" in err_l or "timeout" in err_l:
            raise SourceError("таймаут")
        if "403" in err_l or "forbidden" in err_l:
            raise SourceError("HTTP 403")
        if "429" in err_l or "too many" in err_l:
            raise SourceError("HTTP 429")
        if "captcha" in err_l:
            raise SourceError("блокування TikTok")
        raise SourceError(f"помилка yt-dlp (код {proc.returncode})")

    if not proc.stdout.strip():
        raise SourceError("порожня відповідь")
    return parse_ytdlp_json(proc.stdout)


def fetch_tiktok_embed() -> list[dict[str, Any]]:
    resp = http_get(f"https://www.tiktok.com/embed/@{FETCH_HANDLE}")
    return parse_embed_html(resp.text)


def fetch_proxitok_rss() -> list[dict[str, Any]]:
    resp = http_get(f"https://tiktok.wpme.pl/@{FETCH_HANDLE}/rss")
    return parse_rss_xml(resp.content)


def fetch_rsshub() -> list[dict[str, Any]]:
    resp = http_get(f"https://rsshub.ktachibana.party/tiktok/user/@{FETCH_HANDLE}")
    return parse_rss_xml(resp.content)


def build_sources() -> list[SourceSpec]:
    return [
        SourceSpec("yt-dlp", fetch_ytdlp),
        SourceSpec("TikTok Embed", fetch_tiktok_embed),
        SourceSpec("ProxiTok RSS", fetch_proxitok_rss),
        SourceSpec("RSSHub", fetch_rsshub),
    ]


def fetch_with_cascade(
    sources: list[SourceSpec],
    retry_delay: float = RETRY_DELAY_SEC,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> tuple[str | None, int | None, list[dict[str, Any]], dict[str, str]]:
    """Повертає (active_source_name, source_index, videos, errors_by_source)."""
    errors: dict[str, str] = {}
    for idx, source in enumerate(sources, start=1):
        last_reason = "невідома помилка"
        for attempt in (1, 2):
            try:
                videos = source.fetcher()
                if not videos:
                    raise SourceError("порожній список відео")
                log(f"Джерело {idx} ({source.name}): ок, отримано {len(videos)} відео")
                return source.name, idx, videos, errors
            except SourceError as exc:
                last_reason = str(exc)
            except Exception as exc:
                last_reason = f"непередбачена помилка ({type(exc).__name__})"

            if attempt == 1:
                log(
                    f"Джерело {idx} ({source.name}): збій спроба 1/2 ({last_reason}), "
                    f"повтор через {retry_delay:.0f} с"
                )
                if retry_delay > 0:
                    sleep_fn(retry_delay)
            else:
                log(f"Джерело {idx} ({source.name}): не відповіло ({last_reason})")
        errors[source.name] = last_reason
    return None, None, [], errors


def default_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "initialized": False,
        "seen_ids": [],
        "high_watermark_id": None,
        "high_watermark_ts": 0,
        "consecutive_failures": 0,
        "alert_active": False,
        "last_alert_at": None,
        "primary_down_since": None,
        "degraded_notified": False,
        "last_active_source": None,
        "last_heartbeat_date": None,
        "daily_stats": {
            "fallback_switches": 0,
            "source_failures": 0,
            "failed_runs": 0,
        },
    }


def load_state(state_path: Path = STATE_FILE) -> dict[str, Any]:
    state = default_state()
    if not state_path.is_file():
        return state
    try:
        raw = state_path.read_text(encoding="utf-8").strip()
        if not raw:
            return state
        loaded = json.loads(raw)
        if not isinstance(loaded, dict):
            return state
    except (OSError, json.JSONDecodeError):
        log("Попередження: не вдалося прочитати state.json, починаємо з чистого стану")
        return state

    for key in (
        "initialized",
        "high_watermark_id",
        "high_watermark_ts",
        "consecutive_failures",
        "alert_active",
        "last_alert_at",
        "primary_down_since",
        "degraded_notified",
        "last_active_source",
        "last_heartbeat_date",
    ):
        if key in loaded:
            state[key] = loaded[key]

    seen_raw = loaded.get("seen_ids")
    if isinstance(seen_raw, list):
        clean_ids = [str(v) for v in seen_raw if VIDEO_ID_RE.match(str(v))]
        state["seen_ids"] = trim_seen_ids(clean_ids)

    daily = loaded.get("daily_stats")
    if isinstance(daily, dict):
        for stat_key in ("fallback_switches", "source_failures", "failed_runs"):
            try:
                state["daily_stats"][stat_key] = max(0, int(daily.get(stat_key, 0)))
            except (TypeError, ValueError):
                state["daily_stats"][stat_key] = 0
    return state


def save_state(state: dict[str, Any], state_path: Path = STATE_FILE) -> None:
    state["schema_version"] = SCHEMA_VERSION
    state["seen_ids"] = trim_seen_ids(state.get("seen_ids") or [])
    tmp_path = state_path.with_suffix(state_path.suffix + ".tmp")
    content = json.dumps(state, ensure_ascii=False, indent=2) + "\n"
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, state_path)


def trim_seen_ids(ids: list[str], limit: int = MAX_SEEN_IDS) -> list[str]:
    unique = {str(v) for v in ids if VIDEO_ID_RE.match(str(v))}
    return sorted(unique, key=lambda v: int(v), reverse=True)[:limit]


def update_high_watermark(state: dict[str, Any], video: dict[str, Any]) -> None:
    vid = video["id"]
    cur_hw_id = str(state.get("high_watermark_id") or "")
    if not cur_hw_id.isdigit() or int(vid) > int(cur_hw_id):
        state["high_watermark_id"] = vid
    v_ts = int(video.get("timestamp") or 0)
    cur_hw_ts = int(state.get("high_watermark_ts") or 0)
    if v_ts > cur_hw_ts:
        state["high_watermark_ts"] = v_ts


def is_new_video(video: dict[str, Any], state: dict[str, Any]) -> bool:
    vid = video["id"]
    if vid in set(state.get("seen_ids") or []):
        return False
    hw_id_raw = str(state.get("high_watermark_id") or "")
    if hw_id_raw.isdigit() and int(vid) <= int(hw_id_raw):
        return False
    hw_ts = int(state.get("high_watermark_ts") or 0)
    v_ts = int(video.get("timestamp") or 0)
    if hw_ts > 0 and v_ts > 0 and v_ts < hw_ts:
        return False
    return True


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def send_telegram(
    text: str,
    token: str,
    chat_id: str,
    disable_notification: bool = False,
    parse_mode: str | None = "HTML",
    max_attempts: int = TELEGRAM_MAX_ATTEMPTS,
    retry_delay: float = TELEGRAM_RETRY_DELAY_SEC,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Відправляє повідомлення в Telegram. НІКОЛИ не логує URL або секрети."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    safe_text = text if len(text) <= MAX_TG_TEXT_LEN else text[: MAX_TG_TEXT_LEN - 1] + "…"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": safe_text,
        "disable_notification": bool(disable_notification),
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode

    for attempt in range(1, max_attempts + 1):
        try:
            resp = requests.post(url, json=payload, timeout=TELEGRAM_TIMEOUT_SEC)
        except requests.Timeout:
            log(f"Telegram: таймаут спроба {attempt}/{max_attempts}")
            if attempt < max_attempts:
                sleep_fn(retry_delay)
            continue
        except requests.RequestException as exc:
            # НЕ виводимо str(exc), оскільки там може бути URL із токеном
            log(f"Telegram: помилка мережі спроба {attempt}/{max_attempts} ({type(exc).__name__})")
            if attempt < max_attempts:
                sleep_fn(retry_delay)
            continue

        if resp.status_code == 200:
            try:
                body = resp.json()
            except ValueError:
                body = {"ok": False}
            if body.get("ok"):
                log("Telegram: повідомлення надіслано")
                return True
            log(f"Telegram: відхилено API спроба {attempt}/{max_attempts}")
        elif resp.status_code == 400 and parse_mode:
            # Безпечний відкат на звичайний текст без форматування
            log("Telegram: HTTP 400 з HTML, повтор звичайним текстом")
            payload.pop("parse_mode", None)
            parse_mode = None
            continue
        elif resp.status_code == 429:
            wait_sec = retry_delay
            try:
                retry_after = int(resp.json().get("parameters", {}).get("retry_after", 3))
                wait_sec = float(min(max(retry_after, 1), 10))
            except (ValueError, TypeError):
                pass
            log(f"Telegram: обмеження частоти (HTTP 429), пауза {wait_sec:.0f} с")
            if attempt < max_attempts:
                sleep_fn(wait_sec)
            continue
        elif 500 <= resp.status_code < 600:
            log(f"Telegram: тимчасова помилка сервера (HTTP {resp.status_code}) спроба {attempt}/{max_attempts}")
            if attempt < max_attempts:
                sleep_fn(retry_delay)
            continue
        else:
            log(f"Telegram: помилка відправки (HTTP {resp.status_code})")
            return False

        if attempt < max_attempts:
            sleep_fn(retry_delay)
    return False


def format_video_message(video: dict[str, Any]) -> str:
    video_id = video["id"]
    link = f"https://www.tiktok.com/@{DISPLAY_HANDLE}/video/{video_id}"
    desc = truncate_text(clean_description(video.get("desc") or ""))
    lines = [f"<b>Нове відео @{html.escape(DISPLAY_HANDLE)}!</b>"]
    if desc:
        lines.append("")
        lines.append(html.escape(desc))
    lines.append("")
    lines.append(html.escape(link))
    return "\n".join(lines)


def format_outage_message(
    consecutive_failures: int,
    errors: dict[str, str],
    is_reminder: bool = False,
) -> str:
    header = (
        f"<b>Нагадування: моніторинг @{html.escape(DISPLAY_HANDLE)} усе ще не працює</b>"
        if is_reminder
        else f"<b>Тривога: моніторинг @{html.escape(DISPLAY_HANDLE)} не може отримати дані</b>"
    )
    lines = [header, f"Провалів підряд: {consecutive_failures}", ""]
    for src_name, reason in errors.items():
        lines.append(f"• {html.escape(src_name)}: {html.escape(reason)}")
    return "\n".join(lines)


def format_recovery_message(active_source: str) -> str:
    return (
        f"<b>Відбій:</b> моніторинг @{html.escape(DISPLAY_HANDLE)} знову працює.\n"
        f"Спрацювало джерело: {html.escape(active_source)}."
    )


def format_degraded_message(primary_name: str, active_source: str) -> str:
    return (
        f"<b>Попередження:</b> основне джерело ({html.escape(primary_name)}) "
        f"не працює понад 12 годин.\n"
        f"Моніторинг @{html.escape(DISPLAY_HANDLE)} тримається на запасному: "
        f"{html.escape(active_source)}."
    )


def format_startup_message(active_source: str, count: int) -> str:
    return (
        f"<b>Моніторинг @{html.escape(DISPLAY_HANDLE)} запущено!</b>\n"
        f"Активне джерело: {html.escape(active_source)}\n"
        f"Збережено поточних відео як бачені: {count}"
    )


def format_heartbeat_message(
    active_source: str,
    primary_name: str,
    primary_ok: bool,
    stats: dict[str, int],
) -> str:
    primary_status = (
        "працює"
        if primary_ok
        else f"тимчасово недоступне ({html.escape(primary_name)})"
    )
    return (
        f"<b>Щоденний пульс:</b> моніторинг @{html.escape(DISPLAY_HANDLE)} живий.\n"
        f"Активне джерело: {html.escape(active_source)}\n"
        f"Основне джерело: {primary_status}\n"
        f"За добу зафіксовано: перемикань — {stats.get('fallback_switches', 0)}, "
        f"збоїв джерел — {stats.get('source_failures', 0)}, "
        f"повних збоїв — {stats.get('failed_runs', 0)}"
    )


def run_cycle(
    state: dict[str, Any],
    sources: list[SourceSpec],
    notify_fn: Callable[..., bool],
    now_utc: datetime | None = None,
    retry_delay: float = RETRY_DELAY_SEC,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Виконує один повний цикл перевірки.

    Повертає True, якщо значущий стан змінився і state.json потрібно зберегти.
    """
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    now_iso = format_iso_utc(now)
    now_kyiv = now.astimezone(KYIV_TZ)
    today_kyiv = now_kyiv.strftime("%Y-%m-%d")

    primary_name = sources[0].name if sources else "yt-dlp"
    stats = state.setdefault(
        "daily_stats",
        {"fallback_switches": 0, "source_failures": 0, "failed_runs": 0},
    )
    significant_change = False

    active_source, active_idx, videos, errors = fetch_with_cascade(
        sources, retry_delay=retry_delay, sleep_fn=sleep_fn
    )

    # Сценарій 1: УСІ джерела провалилися
    if active_source is None or active_idx is None:
        failures = int(state.get("consecutive_failures") or 0) + 1
        state["consecutive_failures"] = failures
        stats["failed_runs"] = int(stats.get("failed_runs", 0)) + 1
        stats["source_failures"] = int(stats.get("source_failures", 0)) + len(errors)
        significant_change = True

        if failures >= ALERT_THRESHOLD:
            if not state.get("alert_active"):
                sent = notify_fn(format_outage_message(failures, errors, is_reminder=False))
                if sent:
                    state["alert_active"] = True
                    state["last_alert_at"] = now_iso
            else:
                last_alert = parse_iso_utc(state.get("last_alert_at"))
                if last_alert is None or (now - last_alert).total_seconds() >= ALERT_REMINDER_SEC:
                    sent = notify_fn(format_outage_message(failures, errors, is_reminder=True))
                    if sent:
                        state["last_alert_at"] = now_iso
        else:
            log(f"Усі джерела не відповіли ({failures}/{ALERT_THRESHOLD}), тривогу ще не шлемо")
        return significant_change

    # Сценарій 2: Отримали відео (з основного або запасного джерела)
    prev_failures = int(state.get("consecutive_failures") or 0)
    if prev_failures > 0:
        state["consecutive_failures"] = 0
        significant_change = True

    if state.get("alert_active"):
        if notify_fn(format_recovery_message(active_source)):
            state["alert_active"] = False
            state["last_alert_at"] = None
            significant_change = True

    # Деградація основного джерела (#1)
    primary_ok = active_idx == 1
    if primary_ok:
        if state.get("primary_down_since") is not None or state.get("degraded_notified"):
            state["primary_down_since"] = None
            state["degraded_notified"] = False
            significant_change = True
        if state.get("last_active_source") != active_source and significant_change:
            state["last_active_source"] = active_source
    else:
        down_since = parse_iso_utc(state.get("primary_down_since"))
        if down_since is None:
            state["primary_down_since"] = now_iso
            state["degraded_notified"] = False
            state["last_active_source"] = active_source
            stats["fallback_switches"] = int(stats.get("fallback_switches", 0)) + 1
            stats["source_failures"] = int(stats.get("source_failures", 0)) + len(errors)
            significant_change = True
        else:
            if state.get("last_active_source") != active_source:
                state["last_active_source"] = active_source
                stats["fallback_switches"] = int(stats.get("fallback_switches", 0)) + 1
                stats["source_failures"] = int(stats.get("source_failures", 0)) + len(errors)
                significant_change = True
            elapsed = (now - down_since).total_seconds()
            if elapsed >= DEGRADED_THRESHOLD_SEC and not state.get("degraded_notified"):
                sent = notify_fn(
                    format_degraded_message(primary_name, active_source),
                    disable_notification=True,
                )
                if sent:
                    state["degraded_notified"] = True
                    significant_change = True

    # Перший запуск: зберігаємо все як бачене без спаму старими роликами
    if not state.get("initialized"):
        seen = list(state.get("seen_ids") or [])
        for video in videos:
            seen.append(video["id"])
            update_high_watermark(state, video)
        state["seen_ids"] = trim_seen_ids(seen)
        state["initialized"] = True
        state["last_active_source"] = active_source
        notify_fn(format_startup_message(active_source, len(videos)))
        log(f"Перший запуск: збережено {len(videos)} відео як бачені")
        return True

    # Звичайний запуск: шукаємо справді нові відео (хронологічно від старіших до новіших)
    new_videos = [v for v in videos if is_new_video(v, state)]
    new_videos.sort(key=lambda v: (v["timestamp"], int(v["id"])))

    if new_videos:
        log(f"Знайдено нових відео: {len(new_videos)}")
        seen = list(state.get("seen_ids") or [])
        for video in new_videos:
            if not notify_fn(format_video_message(video)):
                log("Telegram: зупиняємо обробку нових відео, повторимо на наступному запуску")
                break
            seen.append(video["id"])
            update_high_watermark(state, video)
            significant_change = True
        state["seen_ids"] = trim_seen_ids(seen)
        state["last_active_source"] = active_source
    else:
        log(f"Джерело {active_idx} ({active_source}): нових відео немає")

    # Щоденний пульс (раз на добу після 20:00 за Києвом)
    if (
        now_kyiv.hour >= HEARTBEAT_HOUR_KYIV
        and state.get("last_heartbeat_date") != today_kyiv
    ):
        sent = notify_fn(
            format_heartbeat_message(active_source, primary_name, primary_ok, stats),
            disable_notification=True,
        )
        if sent:
            state["last_heartbeat_date"] = today_kyiv
            state["last_active_source"] = active_source
            state["daily_stats"] = {
                "fallback_switches": 0,
                "source_failures": 0,
                "failed_runs": 0,
            }
            significant_change = True

    return significant_change


def probe_sources(sources: list[SourceSpec]) -> int:
    """Жива діагностика всіх джерел (без Telegram і без зміни state.json)."""
    ok_count = 0
    for idx, source in enumerate(sources, start=1):
        started = time.monotonic()
        try:
            videos = source.fetcher()
            elapsed = time.monotonic() - started
            sample_ids = ", ".join(v["id"] for v in videos[:3])
            log(
                f"Джерело {idx} ({source.name}): ОК за {elapsed:.2f} с, "
                f"відео: {len(videos)}, топ-3: {sample_ids}"
            )
            ok_count += 1
        except SourceError as exc:
            elapsed = time.monotonic() - started
            log(f"Джерело {idx} ({source.name}): ЗБІЙ за {elapsed:.2f} с ({exc})")
        except Exception as exc:
            elapsed = time.monotonic() - started
            log(f"Джерело {idx} ({source.name}): ЗБІЙ за {elapsed:.2f} с ({type(exc).__name__})")
    log(f"Підсумок перевірки: працюють {ok_count}/{len(sources)} джерел")
    return 0 if ok_count > 0 else 1


def main(argv: list[str] | None = None) -> int:
    configure_stdout()
    load_local_env()

    parser = argparse.ArgumentParser(
        description=f"Моніторинг нових відео TikTok @{DISPLAY_HANDLE}"
    )
    parser.add_argument(
        "--probe",
        action="store_true",
        help="Перевірити всі джерела наживо без зміни state.json і без Telegram",
    )
    parser.add_argument(
        "--test-telegram",
        action="store_true",
        help="Надіслати одне тестове повідомлення в Telegram",
    )
    args = parser.parse_args(argv)

    sources = build_sources()
    if args.probe:
        return probe_sources(sources)

    token, chat_id = get_telegram_credentials()
    if not token or not chat_id:
        log("Помилка конфігурації: змінні середовища BOT_TOKEN або CHAT_ID не задано")
        return 1

    def notify(
        text: str,
        disable_notification: bool = False,
        parse_mode: str | None = "HTML",
    ) -> bool:
        return send_telegram(
            text=text,
            token=token,
            chat_id=chat_id,
            disable_notification=disable_notification,
            parse_mode=parse_mode,
        )

    if args.test_telegram:
        msg = (
            f"<b>Тест зв'язку:</b> моніторинг @{html.escape(DISPLAY_HANDLE)} "
            f"успішно підключено до Telegram."
        )
        return 0 if notify(msg) else 1

    state = load_state(STATE_FILE)
    changed = run_cycle(state=state, sources=sources, notify_fn=notify)
    if changed:
        save_state(state, STATE_FILE)
        log("Стан оновлено: state.json збережено")
    else:
        log("Стан не змінився: state.json не перезаписуємо")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
