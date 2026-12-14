import logging
import os
import shutil

from .links import (
    DEFAULT_API_BASE,
    build_api_download_url,
    safe_filename,
    scrape_link,
)
from .worker import download_file_aria2, upload_file_to_telegram

LOGGER = logging.getLogger(__name__)

DEFAULT_SETTINGS = {
    "api_base": DEFAULT_API_BASE,
    "api_attempts": 3,
    "aria2_attempts": 4,
    "download_timeout": 1800,
}


def normalize_settings(settings=None):
    merged = dict(DEFAULT_SETTINGS)
    if settings:
        for key, value in settings.items():
            if value is not None:
                merged[key] = value
    merged["api_base"] = str(merged.get("api_base") or DEFAULT_API_BASE).rstrip("/")
    for key, fallback, low in (
        ("api_attempts", 3, 1),
        ("aria2_attempts", 4, 1),
    ):
        try:
            merged[key] = max(low, int(merged.get(key) or fallback))
        except (TypeError, ValueError):
            merged[key] = fallback
    try:
        merged["download_timeout"] = max(30, int(merged.get("download_timeout") or 1800))
    except (TypeError, ValueError):
        merged["download_timeout"] = 1800
    return merged


class MegaRuntime:
    def __init__(self, store, settings=None):
        self.store = store
        self.settings = normalize_settings(settings)
        self._session = None

    def update_settings(self, settings=None):
        self.settings = normalize_settings(settings)

    async def get_session(self):
        import aiohttp

        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=90)
            self._session = aiohttp.ClientSession(timeout=timeout)
        return self._session

    async def close(self):
        session = self._session
        self._session = None
        if session is not None and not session.closed:
            await session.close()

    async def process(self, item):
        if item.get("kind") == "source":
            await self._process_source(item)
        else:
            await self._process_file(item)

    async def _process_source(self, item):
        session = await self.get_session()
        folder_name, files = await scrape_link(
            session,
            self.settings["api_base"],
            item["source_link"],
            attempts=self.settings["api_attempts"],
        )
        added, skipped = await self.store.enqueue_files(
            item["user_id"],
            item.get("chat_id") or item["user_id"],
            files,
            source_link=item["source_link"],
            folder_name=folder_name,
        )
        await self.store.delete_item(item["_id"])
        LOGGER.info(
            "MEGA source rescraped: %s files added=%s skipped=%s",
            item.get("source_link"),
            added,
            skipped,
        )

    async def _process_file(self, item):
        from bot import DOWNLOAD_DIR
        from bot.core.tg_client import TgClient

        user_id = int(item["user_id"])
        chat_id = int(item.get("chat_id") or user_id)
        filename = safe_filename(item.get("name") or "file")
        key = str(item.get("key") or "item")
        temp_dir = os.path.join(
            str(DOWNLOAD_DIR or ".").rstrip("/\\"),
            f"megaq_{user_id}_{key}",
        )
        shutil.rmtree(temp_dir, ignore_errors=True)
        os.makedirs(temp_dir, exist_ok=True)
        dest_path = os.path.join(temp_dir, filename)
        try:
            download_url = str(item.get("download_url") or "").strip()
            if not download_url and item.get("source_link"):
                download_url = build_api_download_url(
                    self.settings["api_base"],
                    item["source_link"],
                    item["name"],
                )
            await download_file_aria2(
                download_url,
                dest_path,
                expected_size=int(item.get("size_bytes") or 0),
                attempts=self.settings["aria2_attempts"],
                timeout=self.settings["download_timeout"],
            )
            actual_size = os.path.getsize(dest_path)
            upload_chat, message_id = await upload_file_to_telegram(
                TgClient.bot,
                dest_path,
                filename,
                actual_size,
                chat_id,
                fallback_chat_id=user_id if chat_id != user_id else None,
                source_link=str(item.get("source_link") or ""),
            )
            await self.store.mark_completed(item["_id"], upload_chat, message_id)
            LOGGER.info(
                "MEGA queue uploaded [%s] %s (%s bytes) -> chat %s msg %s",
                item["_id"],
                filename,
                actual_size,
                upload_chat,
                message_id,
            )
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
