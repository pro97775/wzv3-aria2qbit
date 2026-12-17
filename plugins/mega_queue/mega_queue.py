import os
import tempfile
from contextlib import suppress
from html import escape

from bot import LOGGER
from bot.core.plugin_manager import get_plugin_manager
from bot.helper.ext_utils.bot_utils import new_task
from bot.helper.telegram_helper.message_utils import (
    delete_message,
    edit_message,
    send_file,
    send_message,
)

from .links import (
    DEFAULT_API_BASE,
    build_links_txt,
    extract_mega_links,
    scrape_link,
)

DEFAULT_SETTINGS = {
    "api_base": DEFAULT_API_BASE,
    "api_attempts": 3,
}

_LEGACY_API_BASES = {
    "https://samra-mega-api.smpost-tempmail.workers.dev",
    "https://mega-api-worker.krishnalucky193.workers.dev",
}


def normalize_settings(config):
    merged = dict(DEFAULT_SETTINGS)
    if config:
        for key in DEFAULT_SETTINGS:
            if config.get(key) is not None:
                merged[key] = config[key]
    api_base = str(merged.get("api_base") or DEFAULT_API_BASE).rstrip("/")
    if api_base in _LEGACY_API_BASES:
        api_base = DEFAULT_API_BASE
    merged["api_base"] = api_base
    try:
        merged["api_attempts"] = max(1, int(merged.get("api_attempts") or 3))
    except (TypeError, ValueError):
        merged["api_attempts"] = 3
    return merged


def _effective_settings():
    try:
        cfg = get_plugin_manager().effective_config("mega_queue")
    except Exception:
        cfg = {}
    return normalize_settings(cfg)


def _source_text(message):
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    parts = str(text).split(None, 1)
    args = parts[1].strip() if len(parts) > 1 else ""
    if not args and getattr(message, "reply_to_message", None):
        reply = message.reply_to_message
        args = (
            getattr(reply, "text", None)
            or getattr(reply, "caption", None)
            or ""
        ).strip()
    return args


async def _scrape_links(links, settings):
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=90)
    scraped = 0
    collected = []
    failed = []
    async with aiohttp.ClientSession(timeout=timeout) as session:
        for link in links:
            try:
                _folder_name, files = await scrape_link(
                    session,
                    settings["api_base"],
                    link,
                    attempts=settings["api_attempts"],
                )
            except Exception as exc:
                failed.append((link, str(exc) or exc.__class__.__name__))
                continue
            scraped += 1
            collected.extend(files)
    return scraped, collected, failed


async def _update_status(status, message, text):
    if status is not None and not isinstance(status, str):
        await edit_message(status, text)
    else:
        await send_message(message, text)


@new_task
async def mega_command(_, message):
    args = _source_text(message)
    if not args:
        return await send_message(
            message,
            "<b>Usage:</b> <code>/mega &lt;mega link(s)&gt;</code>\n"
            "Scrape video files from MEGA links and receive their links in a TXT file.",
        )

    links = extract_mega_links(args)
    if not links:
        return await send_message(
            message,
            "<b>No valid MEGA link found.</b>\n"
            "Usage: <code>/mega &lt;mega link(s)&gt;</code>",
        )

    status = await send_message(
        message,
        f"🔍 <b>Scraping {len(links)} MEGA link(s) for video files through MEGA Indexer API…</b>",
    )
    settings = _effective_settings()
    try:
        scraped, collected, failed = await _scrape_links(links, settings)
    except Exception as exc:
        LOGGER.error(f"mega_queue: scrape command failed: {exc}", exc_info=True)
        scraped, collected = 0, []
        failed = [("", str(exc) or exc.__class__.__name__)]

    content = build_links_txt(collected)
    if not content:
        lines = [
            "<b>❌ No video links could be scraped.</b>",
            f"┟ <b>Source links</b> → <code>{len(links)}</code>",
            f"┖ <b>Failed links</b> → <code>{len(failed)}</code>",
        ]
        for link, error in failed[:5]:
            lines.append(
                f"• <code>{escape(link or 'request')}</code>\n"
                f"  <i>{escape(error[:240])}</i>"
            )
        return await _update_status(status, message, "\n".join(lines))

    link_count = len(content.splitlines())
    caption = (
        "<b>☁ MEGA video links</b>\n"
        f"┟ <b>Links scraped</b> → <code>{scraped}/{len(links)}</code>\n"
        f"┠ <b>Video links</b> → <code>{link_count}</code>\n"
        f"┖ <b>Failed links</b> → <code>{len(failed)}</code>"
    )
    if failed:
        failure_lines = [
            f"• <code>{escape(link or 'request')}</code>: "
            f"<i>{escape(error[:120])}</i>"
            for link, error in failed[:3]
        ]
        failure_block = "\n\n<b>Failed:</b>\n" + "\n".join(failure_lines)
        if len(caption) + len(failure_block) <= 1000:
            caption += failure_block

    with tempfile.TemporaryDirectory(prefix="megaq_") as tmpdir:
        path = os.path.join(tmpdir, "mega_video_links.txt")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        result = await send_file(message, path, caption=caption)

    if isinstance(result, str):
        return await _update_status(
            status,
            message,
            f"❌ <b>Failed to send TXT file:</b> <i>{escape(result)}</i>",
        )
    if status is not None and not isinstance(status, str):
        with suppress(Exception):
            await delete_message(status)
