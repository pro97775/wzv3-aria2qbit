import asyncio
import hashlib
import re
from html import unescape
from urllib.parse import quote, urljoin

DEFAULT_API_BASE = "https://1-mega.izaz.workers.dev"

_MEGA_HOST = r"(?:https?://)?(?:www\.)?mega\.(?:nz|co\.nz)"
_LEGACY_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9.-]){_MEGA_HOST}/#(?P<kind>F?!)(?P<id>[A-Za-z0-9_-]+)!(?P<key>[A-Za-z0-9_-]+)"
)
_NEW_RE = re.compile(
    rf"(?i)(?<![A-Za-z0-9.-]){_MEGA_HOST}/(?P<kind>folder|file)/(?P<id>[A-Za-z0-9_-]+)"
    rf"(?:(?:#|%23)(?P<key>[A-Za-z0-9_-]+))?"
)
_PREFIX_RE = re.compile(rf"(?i)^{_MEGA_HOST}/")
_PUBLIC_LINK_RE = re.compile(
    r"https://mega\.nz/(folder|file)/([A-Za-z0-9_-]+)#([A-Za-z0-9_-]+)",
    re.I,
)

_ITEM_RE = re.compile(
    r'<div\s+onclick="navigate\(\'(?P<href>[^\']+)\'\)"[^>]*>.*?'
    r'<span class="block text-sm font-semibold[^"]*">(?P<name>[^<]*)</span>\s*'
    r'<span class="block text-xs text-gray-400 mt-0\.5">(?P<meta>[^<]*)</span>',
    re.S,
)
_BREADCRUMB_RE = re.compile(
    r'<span class="text-indigo-300 font-semibold[^"]*">(?P<name>[^<]*)</span>',
    re.S,
)
_FILE_NAME_RE = re.compile(
    r'<span class="block text-sm font-semibold[^"]*">(?P<name>[^<]*)</span>',
    re.S,
)
_FILE_META_RE = re.compile(
    r'<span class="block text-xs text-gray-400 mt-0\.5">(?P<meta>[^<]*)</span>',
    re.S,
)
_TITLE_RE = re.compile(r"<title>(?P<name>.*?)</title>", re.I | re.S)
_DOWNLOAD_LINK_RE = re.compile(
    r'<a\s+href="(?P<href>[^"]+)"[^>]*>\s*Download\s*</a>',
    re.I | re.S,
)
_SIZE_RE = re.compile(r"([\d.]+)\s*(bytes?|B|KB|MB|GB|TB)\b", re.I)
_SIZE_UNITS = {
    "b": 1,
    "byte": 1,
    "bytes": 1,
    "kb": 1024,
    "mb": 1024**2,
    "gb": 1024**3,
    "tb": 1024**4,
}

_API_RETRY_STATUSES = {429, 500, 502, 503, 504, 520, 521, 522, 523, 524}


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
    normalized = normalize_mega_url(link)
    match = _PUBLIC_LINK_RE.fullmatch(normalized)
    if not match:
        raise MegaApiError("MEGA link must include a folder/file handle and #key")
    kind, handle, key = match.groups()
    route = "p" if kind.lower() == "folder" else "pf"
    return f"{base}/{route}/{quote(handle, safe='')}/{quote(key, safe='')}"


def build_links_txt(files):
    lines = []
    seen = set()
    for item in files or ():
        url = str(item.get("download_url") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        lines.append(url)
    return "\n".join(lines) + ("\n" if lines else "")


def file_key(name, size):
    raw = f"{str(name or '').strip().lower()}|{int(size or 0)}"
    return hashlib.sha256(raw.encode("utf-8", errors="ignore")).hexdigest()[:12]


def _clean_text(value):
    return unescape(re.sub(r"\s+", " ", str(value or ""))).strip()


def _parse_size(text):
    match = _SIZE_RE.search(str(text or ""))
    if not match:
        return 0
    try:
        number = float(match.group(1))
    except (TypeError, ValueError):
        return 0
    unit = _SIZE_UNITS.get(match.group(2).lower(), 0)
    return max(0, int(number * unit))


def _make_file(name, size_bytes, download_url, file_id=""):
    return {
        "name": name,
        "size_bytes": max(0, int(size_bytes or 0)),
        "download_url": download_url,
        "file_id": file_id,
        "is_video": classify_media(name) == "video",
    }


def parse_folder_page(html_text, page_url):
    text = str(html_text or "")
    folder_match = _BREADCRUMB_RE.search(text)
    folder_name = _clean_text(folder_match.group("name")) if folder_match else ""
    files = []
    folders = []
    for item in _ITEM_RE.finditer(text):
        href = unescape(item.group("href")).strip()
        name = _clean_text(item.group("name"))
        meta = _clean_text(item.group("meta"))
        if not href or not name:
            continue
        target = urljoin(page_url, href)
        if meta.lower().startswith("folder"):
            folders.append(target)
            continue
        file_id = ""
        if "/download/" in target:
            file_id = target.rstrip("/").rsplit("/", 1)[-1]
        files.append(_make_file(name, _parse_size(meta), target, file_id))
    return folder_name, files, folders


def parse_file_page(html_text, page_url):
    text = str(html_text or "")
    name_match = _FILE_NAME_RE.search(text) or _TITLE_RE.search(text)
    if not name_match:
        return None
    name = _clean_text(name_match.group("name"))
    if not name:
        return None
    meta_match = _FILE_META_RE.search(text)
    size_bytes = _parse_size(meta_match.group("meta")) if meta_match else 0
    download_match = _DOWNLOAD_LINK_RE.search(text)
    if download_match:
        download_url = urljoin(page_url, unescape(download_match.group("href")).strip())
    else:
        download_url = page_url.rstrip("/") + "/download"
    file_id_match = re.search(r"/pf/([^/]+)/", page_url)
    file_id = file_id_match.group(1) if file_id_match else ""
    return _make_file(name, size_bytes, download_url, file_id)


def normalize_scraped_files(files):
    files = [item for item in (files or ()) if item]
    if not files:
        raise MegaApiError("No downloadable files found in MEGA folder")
    videos = [
        item
        for item in files
        if item.get("is_video") or classify_media(item.get("name")) == "video"
    ]
    if not videos:
        raise MegaApiError("No video files found in MEGA folder")
    unique = {}
    for item in videos:
        unique_key = (
            item.get("file_id")
            or item.get("download_url")
            or file_key(item["name"], item.get("size_bytes", 0))
        )
        unique[unique_key] = item
    return list(unique.values())


async def _fetch_page(session, url, attempts=3, timeout=45):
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
        return body
    raise MegaApiError(last_error)


async def scrape_link(session, api_base, link, attempts=3, timeout=45):
    base = str(api_base or DEFAULT_API_BASE).rstrip("/")
    normalized = normalize_mega_url(link)
    match = _PUBLIC_LINK_RE.fullmatch(normalized)
    if not match:
        raise MegaApiError("MEGA link must include a folder/file handle and #key")
    kind = match.group(1).lower()
    root_url = build_api_info_url(base, link)
    body = await _fetch_page(session, root_url, attempts, timeout)
    if kind == "file":
        item = parse_file_page(body, root_url)
        if not item:
            raise MegaApiError("Could not parse MEGA file page")
        return "", normalize_scraped_files([item])

    folder_name, files, folders = parse_folder_page(body, root_url)
    queue = list(folders)
    seen = {root_url}
    while queue:
        sub_url = queue.pop(0)
        if sub_url in seen:
            continue
        seen.add(sub_url)
        sub_body = await _fetch_page(session, sub_url, attempts, timeout)
        _, sub_files, sub_folders = parse_folder_page(sub_body, sub_url)
        files.extend(sub_files)
        for child in sub_folders:
            if child not in seen:
                queue.append(child)
    return folder_name, normalize_scraped_files(files)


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
