import asyncio
import contextlib
import logging
import os
import shutil
from html import escape

from .links import classify_media, human_size, with_cache_buster

LOGGER = logging.getLogger(__name__)


def build_aria2_command(aria2_bin, dest_dir, out_name, url):
    return [
        aria2_bin,
        "--dir",
        dest_dir,
        "--out",
        out_name,
        "--allow-overwrite=true",
        "--auto-file-renaming=false",
        "--continue=true",
        "--file-allocation=none",
        "--max-tries=1",
        "--retry-wait=2",
        "--max-connection-per-server=16",
        "--split=10",
        "--min-split-size=10M",
        "--timeout=120",
        "--connect-timeout=30",
        "--summary-interval=0",
        "--console-log-level=warn",
        "--follow-torrent=false",
        "--follow-metalink=false",
        "--user-agent=Mozilla/5.0 (compatible; MegaQueueBot/1.0)",
        url,
    ]


def _cleanup_download(dest_path):
    for path in (dest_path, f"{dest_path}.aria2"):
        with contextlib.suppress(OSError):
            if os.path.exists(path):
                os.remove(path)


async def _kill_process(proc):
    with contextlib.suppress(Exception):
        proc.kill()
    with contextlib.suppress(Exception):
        await proc.wait()


async def download_file_aria2(
    url,
    dest_path,
    expected_size=0,
    attempts=4,
    timeout=1800,
    aria2_bin=None,
    sleep=asyncio.sleep,
):
    if not url:
        raise RuntimeError("Missing MEGA API download URL")
    aria2_bin = aria2_bin or shutil.which("aria2c")
    if not aria2_bin:
        raise RuntimeError("aria2c was not found in PATH")
    dest_dir = os.path.dirname(os.path.abspath(dest_path))
    os.makedirs(dest_dir, exist_ok=True)
    out_name = os.path.basename(dest_path)
    expected_size = max(0, int(expected_size or 0))
    total_attempts = max(1, int(attempts or 1))
    timeout = max(1.0, float(timeout or 1800))
    last_error = None
    best_partial = 0

    for attempt in range(total_attempts):
        _cleanup_download(dest_path)
        attempt_url = with_cache_buster(url, attempt)
        cmd = build_aria2_command(aria2_bin, dest_dir, out_name, attempt_url)
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_error = RuntimeError(f"Failed to start aria2c: {exc}")
            if attempt + 1 < total_attempts:
                await sleep(min(15, 2 * (attempt + 1)))
            continue

        attempt_error = None
        try:
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        except asyncio.TimeoutError:
            await _kill_process(proc)
            attempt_error = RuntimeError(f"aria2c timed out after {int(timeout)}s")
            stderr = b""
        except asyncio.CancelledError:
            await _kill_process(proc)
            raise

        if attempt_error is None and proc.returncode != 0:
            err_text = (stderr or b"").decode("utf-8", errors="ignore").strip()
            attempt_error = RuntimeError(
                f"aria2c failed (exit {proc.returncode}): "
                f"{err_text[:200] or 'no stderr'}"
            )
        elif attempt_error is None:
            size = os.path.getsize(dest_path) if os.path.isfile(dest_path) else 0
            best_partial = max(best_partial, size)
            if size <= 0:
                attempt_error = RuntimeError("Empty download response from aria2c")
            elif expected_size and size != expected_size:
                attempt_error = RuntimeError(
                    f"Incomplete aria2 download ({size}/{expected_size} bytes)"
                )
            else:
                return dest_path
        _cleanup_download(dest_path)
        last_error = attempt_error or RuntimeError("aria2c download failed")
        if best_partial and "partial" not in str(last_error).lower():
            last_error = RuntimeError(
                f"{last_error}; largest partial was {best_partial} bytes"
            )
        if attempt + 1 < total_attempts:
            await sleep(min(15, 2 * (attempt + 1)))

    raise last_error or RuntimeError("aria2c download failed")


def build_caption(filename, size_bytes, source_link=""):
    caption = (
        f"<b>{escape(str(filename or 'file'), quote=False)}</b>\n"
        f"<code>{human_size(size_bytes)}</code>"
    )
    if source_link:
        href = escape(str(source_link), quote=True)
        caption += f"\n<a href=\"{href}\">Source</a>"
    return caption


async def _call_with_flood_retry(method, **kwargs):
    from pyrogram.errors import FloodWait

    for attempt in range(3):
        try:
            return await method(**kwargs)
        except FloodWait as exc:
            wait = int(getattr(exc, "value", 5) or 5) + 1
            if attempt == 2:
                raise
            await asyncio.sleep(wait)
    return await method(**kwargs)


async def upload_file_to_telegram(
    bot,
    file_path,
    filename,
    size_bytes,
    chat_id,
    fallback_chat_id=None,
    caption=None,
    source_link="",
):
    caption = caption or build_caption(filename, size_bytes, source_link)
    category = classify_media(filename)

    async def send_as(kind, target):
        if kind == "video":
            return await _call_with_flood_retry(
                bot.send_video,
                chat_id=target,
                video=file_path,
                caption=caption,
                supports_streaming=True,
            )
        if kind == "photo":
            return await _call_with_flood_retry(
                bot.send_photo,
                chat_id=target,
                photo=file_path,
                caption=caption,
            )
        if kind == "audio":
            return await _call_with_flood_retry(
                bot.send_audio,
                chat_id=target,
                audio=file_path,
                caption=caption,
            )
        return await _call_with_flood_retry(
            bot.send_document,
            chat_id=target,
            document=file_path,
            caption=caption,
        )

    targets = [int(chat_id)]
    if fallback_chat_id is not None and int(fallback_chat_id) != targets[0]:
        targets.append(int(fallback_chat_id))
    last_error = None
    for target in targets:
        kinds = [category] + (["document"] if category != "document" else [])
        for kind in kinds:
            try:
                msg = await send_as(kind, target)
                return target, int(getattr(msg, "id", 0) or 0)
            except Exception as exc:
                last_error = exc
    raise RuntimeError(f"Telegram upload failed: {last_error}")


class MegaQueueWorker:
    def __init__(self, store, processor, poll_interval=2.0, logger=None):
        self.store = store
        self.processor = processor
        self.poll_interval = max(0.1, float(poll_interval or 2.0))
        self.logger = logger or LOGGER
        self._wake = asyncio.Event()
        self._task = None

    @property
    def is_running(self):
        return bool(self._task and not self._task.done())

    async def start(self):
        if self.is_running:
            return
        await self.store.reset_active()
        self._wake.clear()
        self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self):
        task = self._task
        self._task = None
        if not task:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    def wake(self):
        self._wake.set()

    async def _run(self):
        while True:
            try:
                item = await self.store.claim_next()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.error("MEGA queue claim failed: %s", exc)
                await asyncio.sleep(self.poll_interval)
                continue
            if item:
                try:
                    await self.processor(item)
                except asyncio.CancelledError:
                    with contextlib.suppress(Exception):
                        await self.store.requeue(item["_id"])
                    raise
                except Exception as exc:
                    self.logger.error(
                        "MEGA queue item failed [%s]: %s", item.get("_id"), exc
                    )
                    with contextlib.suppress(Exception):
                        await self.store.mark_failed(item["_id"], str(exc))
                continue
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_interval)
            except asyncio.TimeoutError:
                pass
