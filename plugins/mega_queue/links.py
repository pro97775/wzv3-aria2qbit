import asyncio
import hashlib
import json
import re
import secrets
from urllib.parse import quote, urlsplit, urlunsplit

DEFAULT_API_BASE = "https://samra-mega-api.smpost-tempmail.workers.dev"

_MEGA_HOST = r"(?:https?://)?(?:www\.)?mega\.(?:nz|co\.nz)"
_LEGACY_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9.-]){_MEGA_HOST}/#(?P<kind>F?!)(?P<id>[A-Za-z0-9_-]+)!(?P<key>[A-Za-z0-9_-]+)"
)
_NEW_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9.-]){_MEGA_HOST}/(?P<kind>folder|file)/(?P<id>[A-Za-z0-9_-]+)"
    rf"(?:(?:#|%23)(?P<key>[A-Za-z0-9_-]+))?"
)
_PREFIX_RE = re.compile(rf"(?i)^{_MEGA_HOST}/")

_API_RETRY_STATUSES = {429, 500, 502, 503, 504}


class MegaApiError(RuntimeError):
    pass


def normalize_mega_url(raw):
    text = str(raw or "").strip()
    if not text:
        return ""
    legacy = _LEGACY_RE.fullmatch(text)
    if legacy:
        kind = "folder" if legacy.group("kind").lower() == "f!" else "file"
        return f"https://mega.nz/{kind}/{legacy.group('id')}#{legacy.group('key')}"
    if not _PREFIX_RE.match(text):
        return ""
    text = text.replace("%23", "#")
    return _PREFIX_RE.sub("https://mega.nz/", text, count=1)


def extract_mega_links(text):
    if not text:
        return []
    found = []
    for match in _LEGACY_RE.finditer(str(text)):
        found.append((match.start(), match.group(0)))
    for match in _NEW_RE.finditer(str(text)):
        found.append((match.start(), match.group(0)))
    found.sort(key=lambda item: item[0])
    links = []
    seen = set()
    for _, raw in found:
        link = normalize_mega_url(raw)
        if link and link not in seen:
            seen.add(link)
            links.append(link)
    return links


def build_api_info_url(api_base, link):
    base = str(api_base or DEFAULT_API_BASE).rstrip("/")
    return f"{base}/info?url={quote(link, safe='')}"


def build_api_download_url(api_base, source_link, name):
    base = str(api_base or DEFAULT_API_BASE).rstrip("/")
    return (
        f"{base}/download?url={quote(source_link, safe='')}"
        f"&name={quote(str(name or 'file'), safe='')}"
    )


def file_key(name, size):
    raw = f"{str(name or '').strip().lower()}|{int(size or 0)}"
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:12]


def source_key(link):
    canonical = normalize_mega_url(link) or str(link or "").strip()
    return hashlib.sha256(canonical.encode("utf-8", errors="ignore")).hexdigest()[:12]


def with_cache_buster(url, attempt):
    parts = urlsplit(url)
    token = f"{int(attempt)}_{secrets.token_hex(4)}"
    query = f"{parts.query}&_cb={token}" if parts.query else f"_cb={token}"
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def _as_int(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _normalize_file(raw, api_base, source_link):
    if not isinstance(raw, dict):
        return None
    name = (
        raw.get("name")
        or raw.get("file_name")
        or raw.get("filename")
        or raw.get("title")
    )
    if not name:
        return None
    name = str(name).strip()
    if not name:
        return None
    size = _as_int(raw.get("size_bytes") or raw.get("size") or raw.get("bytes"))
    download = (
        raw.get("download_url")
        or raw.get("download")
        or raw.get("direct_download")
        or raw.get("link")
        or raw.get("url")
    )
    download = str(download).strip() if download else ""
    if download and not download.lower().startswith(("http://", "https://")):
        download = ""
    if not download:
        download = build_api_download_url(api_base, source_link, name)
    return {
        "name": name,
        "size_bytes": size,
        "download_url": download,
    }


def _collect_files(raw, api_base, source_link, output):
    if isinstance(raw, list):
        for item in raw:
            _collect_files(item, api_base, source_link, output)
        return
    if not isinstance(raw, dict):
        return
    children = raw.get("files")
    if isinstance(children, list):
        for child in children:
            _collect_files(child, api_base, source_link, output)
        return
    item = _normalize_file(raw, api_base, source_link)
    if item:
        output.append(item)


def normalize_api_payload(data, api_base, source_link):
    if isinstance(data, dict) and data.get("error"):
        raise MegaApiError(str(data["error"]))
    if isinstance(data, dict) and data.get("success") is False:
        raise MegaApiError(str(data.get("message") or data.get("error") or "API returned success=false"))
    folder_name = ""
    if isinstance(data, dict):
        folder_name = str(data.get("folder_name") or data.get("name") or "").strip()
    files = []
    _collect_files(data, api_base, source_link, files)
    if not files:
        raise MegaApiError("No downloadable files found in MEGA API response")
    unique = {}
    for item in files:
        unique[file_key(item["name"], item["size_bytes"])] = item
    ordered = list(unique.values())
    if isinstance(data, dict) and not isinstance(data.get("files"), list) and len(ordered) == 1:
        folder_name = ""
    return folder_name, ordered


async def scrape_link(session, api_base, link, attempts=3, timeout=45):
    base = str(api_base or DEFAULT_API_BASE).rstrip("/")
    url = build_api_info_url(base, link)
    last_error = "MEGA API request failed"
    total_attempts = max(1, int(attempts or 1))
    for attempt in range(total_attempts):
        try:
            async with session.get(url, timeout=timeout) as resp:
                status = resp.status
                body = await resp.text()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_error = str(exc) or exc.__class__.__name__
            if attempt + 1 < total_attempts:
                await asyncio.sleep(1.5 * (attempt + 1))
            continue

        esid = status == 400 and (
            "ESID" in body or "expired user session" in body.lower()
        )
        if status in _API_RETRY_STATUSES or esid:
            last_error = f"HTTP {status}: {body.strip()[:180]}"
            if attempt + 1 < total_attempts:
                await asyncio.sleep(1.5 * (attempt + 1))
            continue
        if status != 200:
            raise MegaApiError(f"HTTP {status}: {body.strip()[:180]}")
        try:
            data = json.loads(body)
        except (TypeError, ValueError) as exc:
            raise MegaApiError(f"Invalid JSON response: {body.strip()[:160]}") from exc
        return normalize_api_payload(data, base, link)
    raise MegaApiError(last_error)


def safe_filename(name):
    text = re.sub(r'[\x00-\x1f/\\:*?"<>|]+', " ", str(name or "file")).strip(" .")
    if not text:
        text = "file"
    stem, dot, ext = text.rpartition(".")
    if not dot:
        stem, ext = text, ""
    if len(ext) > 20:
        stem, ext = text, ""
    max_stem = max(1, 180 - len(ext))
    stem = stem[:max_stem].rstrip(" .") or "file"
    return f"{stem}.{ext}" if ext else stem


def human_size(size):
    try:
        value = float(size or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        return "0B"
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    idx = 0
    while value >= 1024 and idx < len(units) - 1:
        value /= 1024
        idx += 1
    return f"{value:.2f}{units[idx]}" if idx else f"{int(value)}B"


_VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".webm", ".ts", ".m4v",
    ".3gp", ".mpeg", ".mpg",
}
_PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif", ".heic", ".tiff"}
_AUDIO_EXTS = {".mp3", ".flac", ".wav", ".aac", ".ogg", ".m4a", ".wma", ".opus"}


def classify_media(filename):
    lower = str(filename or "").lower()
    dot = lower.rfind(".")
    ext = lower[dot:] if dot != -1 else ""
    if ext in _VIDEO_EXTS:
        return "video"
    if ext in _PHOTO_EXTS:
        return "photo"
    if ext in _AUDIO_EXTS:
        return "audio"
    return "document"
