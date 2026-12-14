from contextlib import suppress
from html import escape

from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot import LOGGER
from bot.core.config_manager import Config
from bot.core.plugin_manager import PluginBase, get_plugin_manager
from bot.core.tg_client import TgClient, db_partition_id
from bot.helper.ext_utils.bot_utils import new_task
from bot.helper.ext_utils.db_handler import database
from bot.helper.telegram_helper.message_utils import (
    delete_message,
    edit_message,
    send_message,
)

from .links import extract_mega_links, scrape_link
from .runtime import DEFAULT_SETTINGS, MegaRuntime, normalize_settings
from .store import MegaQueueStore
from .views import PAGE_SIZE, parse_callback, render_menu
from .worker import MegaQueueWorker

_store = None
_runtime = None
_worker = None


def _queue_collection():
    if database.db is None:
        raise RuntimeError(
            "MongoDB is not connected. Configure DATABASE_URL to use the MEGA queue."
        )
    part = TgClient.PARTITION
    if not part:
        bot_id = (Config.BOT_TOKEN or "0:").split(":", 1)[0]
        part = db_partition_id(bot_id)
        TgClient.PARTITION = part
    return database.db.mega_queue[part]


def _effective_settings():
    try:
        cfg = get_plugin_manager().effective_config("mega_queue")
    except Exception:
        cfg = {}
    if not cfg:
        cfg = dict(DEFAULT_SETTINGS)
    return normalize_settings(cfg)


def _settings_with(config):
    merged = dict(DEFAULT_SETTINGS)
    merged.update(dict(config or {}))
    return normalize_settings(merged)


async def _init_components(config_override=None):
    global _store, _runtime, _worker
    try:
        if _store is None:
            _store = MegaQueueStore(_queue_collection())
            try:
                await _store.ensure_indexes()
            except Exception as exc:
                LOGGER.warning(f"mega_queue: could not create indexes: {exc}")
        settings = (
            _settings_with(config_override)
            if config_override is not None
            else _effective_settings()
        )
        if _runtime is None:
            _runtime = MegaRuntime(_store, settings)
        else:
            _runtime.update_settings(settings)
        if _worker is None:
            _worker = MegaQueueWorker(_store, _runtime.process)
        else:
            _worker.store = _store
            _worker.processor = _runtime.process
        if not _worker.is_running:
            await _worker.start()
        else:
            _worker.wake()
        return _store, _runtime, _worker, None
    except Exception as exc:
        return None, None, None, str(exc)


def _markup(rows):
    keyboard = [
        [
            InlineKeyboardButton(text=str(label), callback_data=str(data))
            for label, data in row
        ]
        for row in rows
        if row
    ]
    return InlineKeyboardMarkup(keyboard) if keyboard else None


async def _menu_view(store, user_id, view="queue", page=0):
    counts = await store.get_counts(user_id)
    items, total, page = await store.list_items(user_id, view, page, PAGE_SIZE)
    text, rows = render_menu(
        user_id, view, page, counts, items, total, PAGE_SIZE
    )
    return text, _markup(rows)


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


def _sender_id(message):
    user = getattr(message, "from_user", None)
    if user is not None and getattr(user, "id", None):
        return int(user.id)
    chat = getattr(message, "chat", None)
    return int(getattr(chat, "id", 0) or 0)


class MegaQueuePlugin(PluginBase):
    async def on_load(self):
        cfg = dict(DEFAULT_SETTINGS)
        cfg.update(dict(self.config or {}))
        _, _, _, err = await _init_components(cfg)
        if err:
            LOGGER.warning(f"mega_queue: worker not started yet: {err}")
        else:
            LOGGER.info("mega_queue: worker started (MongoDB queue)")
        return True

    async def on_unload(self):
        global _store, _runtime, _worker
        worker, runtime = _worker, _runtime
        _store = _runtime = _worker = None
        if worker is not None:
            await worker.stop()
        if runtime is not None:
            await runtime.close()
        return True

    async def on_enable(self):
        cfg = dict(DEFAULT_SETTINGS)
        cfg.update(dict(self.config or {}))
        _, _, _, err = await _init_components(cfg)
        if err:
            LOGGER.warning(f"mega_queue: worker not started: {err}")
        return True

    async def on_disable(self):
        global _store, _runtime, _worker
        worker, runtime = _worker, _runtime
        _store = _runtime = _worker = None
        if worker is not None:
            await worker.stop()
        if runtime is not None:
            await runtime.close()
        return True

    async def on_configure(self, config):
        if _runtime is not None:
            _runtime.update_settings(_settings_with(config))
        return True


@new_task
async def mega_command(_, message):
    user_id = _sender_id(message)
    chat_id = int(getattr(getattr(message, "chat", None), "id", 0) or user_id)
    args = _source_text(message)
    store, runtime, worker, err = await _init_components()
    if err:
        return await send_message(
            message, f"❌ <b>MEGA queue unavailable:</b> <i>{escape(err)}</i>"
        )
    if not args:
        text, markup = await _menu_view(store, user_id, "queue", 0)
        prefix = (
            "<b>Send MEGA link(s):</b> <code>/mega &lt;link&gt; [more links...]</code>\n\n"
        )
        return await send_message(message, prefix + text, markup)

    links = extract_mega_links(args)
    if not links:
        return await send_message(
            message,
            "<b>No valid MEGA link found.</b>\n"
            "Usage: <code>/mega &lt;mega link(s)&gt;</code>",
        )

    status = await send_message(
        message,
        f"🔍 <b>Scraping {len(links)} MEGA link(s) through SAMRA API…</b>",
    )
    scraped_links = 0
    added = 0
    skipped = 0
    failed_links = 0
    try:
        session = await runtime.get_session()
        settings = runtime.settings
        for link in links:
            try:
                folder_name, files = await scrape_link(
                    session,
                    settings["api_base"],
                    link,
                    attempts=settings["api_attempts"],
                )
                file_added, file_skipped = await store.enqueue_files(
                    user_id,
                    chat_id,
                    files,
                    source_link=link,
                    folder_name=folder_name or "",
                )
                scraped_links += 1
                added += file_added
                skipped += file_skipped
                if file_added:
                    worker.wake()
            except Exception as exc:
                failed_links += 1
                await store.enqueue_source_failure(user_id, chat_id, link, str(exc))
        worker.wake()
    except Exception as exc:
        LOGGER.error(f"mega_queue: scrape command failed: {exc}", exc_info=True)
    try:
        menu_text, menu_markup = await _menu_view(store, user_id, "queue", 0)
    except Exception as exc:
        LOGGER.error(f"mega_queue: menu render failed: {exc}", exc_info=True)
        menu_text = "<i>Queue saved but menu could not be loaded.</i>"
        menu_markup = None
    summary = (
        "<b>☁ MEGA scrape finished</b>\n"
        f"┟ <b>Links scraped</b> → <code>{scraped_links}/{len(links)}</code>\n"
        f"┠ <b>Files queued</b> → <code>{added}</code>\n"
        f"┠ <b>Duplicates skipped</b> → <code>{skipped}</code>\n"
        f"┖ <b>Failed links</b> → <code>{failed_links}</code>\n\n"
    )
    final_text = f"{summary}{menu_text}"
    if status is not None and not isinstance(status, str):
        await edit_message(status, final_text, menu_markup)
    else:
        await send_message(message, final_text, menu_markup)


@new_task
async def megaqueue_command(_, message):
    user_id = _sender_id(message)
    store, runtime, worker, err = await _init_components()
    if err:
        return await send_message(
            message, f"❌ <b>MEGA queue unavailable:</b> <i>{escape(err)}</i>"
        )
    text = getattr(message, "text", None) or ""
    parts = str(text).split(None, 1)
    view = parts[1].strip().lower() if len(parts) > 1 else "queue"
    if view not in ("queue", "completed", "failed"):
        view = "queue"
    menu_text, menu_markup = await _menu_view(store, user_id, view, 0)
    await send_message(message, menu_text, menu_markup)


@new_task
async def mega_queue_callback(_, query):
    parsed = parse_callback(getattr(query, "data", ""))
    if not parsed:
        with suppress(Exception):
            await query.answer()
        return
    owner_id, action, args = parsed
    from_user = getattr(query, "from_user", None)
    if not from_user or int(from_user.id) != int(owner_id):
        with suppress(Exception):
            await query.answer(
                "This MEGA queue menu is not yours.", show_alert=True
            )
        return
    store, runtime, worker, err = await _init_components()
    if err:
        with suppress(Exception):
            await query.answer(f"MEGA queue unavailable: {err}", show_alert=True)
        return
    if action == "close":
        with suppress(Exception):
            await query.answer("Closed")
        await delete_message(query.message)
        return

    view = "queue"
    page = 0
    if action == "view":
        if len(args) >= 2:
            view = args[0] if args[0] in ("queue", "completed", "failed") else "queue"
            try:
                page = max(0, int(args[1]))
            except (TypeError, ValueError):
                page = 0
        with suppress(Exception):
            await query.answer()
    elif action == "retryall":
        count = await store.retry_failed(owner_id)
        if count:
            worker.wake()
        with suppress(Exception):
            await query.answer(
                f"Retried {count} failed item(s)" if count else "No failed items to retry"
            )
        view, page = "queue", 0
    elif action == "retry":
        key = args[0] if args else ""
        if not key:
            with suppress(Exception):
                await query.answer("Missing item key.", show_alert=True)
            return
        count = await store.retry_failed(owner_id, key=key)
        if count:
            worker.wake()
        with suppress(Exception):
            await query.answer(
                "Retrying failed item…" if count else "Item is no longer failed"
            )
        view, page = "queue", 0
    else:
        with suppress(Exception):
            await query.answer("Unknown menu action.", show_alert=True)
        return

    try:
        counts = await store.get_counts(owner_id)
        items, total, page = await store.list_items(
            owner_id, view, page, PAGE_SIZE
        )
        text, rows = render_menu(
            owner_id, view, page, counts, items, total, PAGE_SIZE
        )
        markup = _markup(rows)
    except Exception as exc:
        LOGGER.error(f"mega_queue: callback render failed: {exc}", exc_info=True)
        with suppress(Exception):
            await query.answer("Failed to load MEGA queue.", show_alert=True)
        return
    await edit_message(query.message, text, markup)
