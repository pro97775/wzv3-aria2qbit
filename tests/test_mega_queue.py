import asyncio
import copy
import importlib
import re
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import yaml

WZ = Path(__file__).resolve().parents[1]
PLUGIN_DIR = WZ / "plugins" / "mega_queue"


def load_modules():
    if "wzplugins.mega_queue" not in sys.modules:
        parent = types.ModuleType("wzplugins")
        parent.__path__ = [str(PLUGIN_DIR.parent)]
        pkg = types.ModuleType("wzplugins.mega_queue")
        pkg.__path__ = [str(PLUGIN_DIR)]
        sys.modules["wzplugins"] = parent
        sys.modules["wzplugins.mega_queue"] = pkg
    return SimpleNamespace(
        links=importlib.import_module("wzplugins.mega_queue.links"),
        store=importlib.import_module("wzplugins.mega_queue.store"),
        views=importlib.import_module("wzplugins.mega_queue.views"),
        worker=importlib.import_module("wzplugins.mega_queue.worker"),
        runtime=importlib.import_module("wzplugins.mega_queue.runtime"),
    )


MODS = load_modules()


class UpdateResult:
    def __init__(self, upserted_id=None, modified_count=0, matched_count=0, deleted_count=0):
        self.upserted_id = upserted_id
        self.modified_count = modified_count
        self.matched_count = matched_count
        self.deleted_count = deleted_count


def _matches(doc, query):
    for key, expected in query.items():
        if isinstance(expected, dict) and "$in" in expected:
            if doc.get(key) not in expected["$in"]:
                return False
        elif doc.get(key) != expected:
            return False
    return True


def _apply_update(doc, update, is_insert=False):
    if is_insert:
        for key, value in (update.get("$setOnInsert") or {}).items():
            doc.setdefault(key, copy.deepcopy(value))
    for key, value in (update.get("$set") or {}).items():
        doc[key] = copy.deepcopy(value)
    for key, value in (update.get("$inc") or {}).items():
        doc[key] = doc.get(key, 0) + value
    for key in (update.get("$unset") or {}):
        doc.pop(key, None)


class FakeCursor:
    def __init__(self, docs):
        self.docs = [copy.deepcopy(doc) for doc in docs]
        self._skip = 0
        self._limit = None
        self._iter = iter(())

    def sort(self, key_or_list):
        pairs = [(key_or_list, 1)] if isinstance(key_or_list, str) else list(key_or_list)
        for field, direction in reversed(pairs):
            self.docs.sort(
                key=lambda doc: (doc.get(field) is None, doc.get(field)),
                reverse=direction == -1,
            )
        return self

    def skip(self, count):
        self._skip = int(count or 0)
        return self

    def limit(self, count):
        self._limit = int(count)
        return self

    def __aiter__(self):
        end = None if self._limit is None else self._skip + self._limit
        self._iter = iter(copy.deepcopy(self.docs[self._skip:end]))
        return self

    async def __anext__(self):
        try:
            return next(self._iter)
        except StopIteration:
            raise StopAsyncIteration


class FakeCollection:
    def __init__(self):
        self.docs = {}

    def _matching(self, query):
        return [doc for doc in self.docs.values() if _matches(doc, query)]

    async def create_index(self, *args, **kwargs):
        return "ok"

    async def find_one(self, query):
        for doc in self._matching(query):
            return copy.deepcopy(doc)
        return None

    def find(self, query):
        return FakeCursor(self._matching(query))

    async def count_documents(self, query):
        return len(self._matching(query))

    async def delete_one(self, query):
        for doc_id, doc in list(self.docs.items()):
            if _matches(doc, query):
                del self.docs[doc_id]
                return UpdateResult(deleted_count=1)
        return UpdateResult()

    async def update_one(self, query, update, upsert=False):
        for doc in self._matching(query):
            _apply_update(doc, update, is_insert=False)
            return UpdateResult(modified_count=1, matched_count=1)
        if not upsert:
            return UpdateResult()
        doc = {k: v for k, v in query.items() if not k.startswith("$")}
        _apply_update(doc, update, is_insert=True)
        _apply_update(doc, update, is_insert=False)
        self.docs[doc["_id"]] = doc
        return UpdateResult(upserted_id=doc["_id"], matched_count=1)

    async def update_many(self, query, update):
        matched = self._matching(query)
        for doc in matched:
            _apply_update(doc, update, is_insert=False)
        return UpdateResult(modified_count=len(matched), matched_count=len(matched))

    async def find_one_and_update(self, query, update, sort=None, return_document=None):
        cursor = FakeCursor(self._matching(query))
        if sort:
            cursor.sort(sort)
        docs = cursor.docs
        if not docs:
            return None
        target = next(doc for doc in self.docs.values() if doc["_id"] == docs[0]["_id"])
        before = copy.deepcopy(target)
        _apply_update(target, update, is_insert=False)
        return copy.deepcopy(target if return_document else before)


class Clock:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        self.value += 1.0
        return self.value


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []

    def get(self, url, timeout=None):
        self.urls.append(url)
        if not self.responses:
            raise AssertionError("No fake response left")
        response = self.responses.pop(0)

        class Context:
            async def __aenter__(self):
                return response

            async def __aexit__(self, *args):
                return False

        return Context()


class FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self.body = body

    async def text(self):
        return self.body


class LinkTests(unittest.TestCase):
    def test_extract_and_normalize_multiple_links(self):
        text = """
        first https://mega.nz/folder/MuQiVSCZ#boZ4lk8jnpHDXFyB2BhBfA
        second mega.nz/file/AbC_123#Key-456
        legacy https://mega.nz/#F!Fld123!OldKey_9
        encoded https://mega.nz/folder/MuQiVSCZ%23boZ4lk8jnpHDXFyB2BhBfA
        skip https://example.com/file/abc#def
        duplicate https://mega.nz/folder/MuQiVSCZ#boZ4lk8jnpHDXFyB2BhBfA
        """
        self.assertEqual(
            MODS.links.extract_mega_links(text),
            [
                "https://mega.nz/folder/MuQiVSCZ#boZ4lk8jnpHDXFyB2BhBfA",
                "https://mega.nz/file/AbC_123#Key-456",
                "https://mega.nz/folder/Fld123#OldKey_9",
            ],
        )
        self.assertEqual(MODS.links.extract_mega_links("nothing here"), [])

    def test_api_urls_encode_hash_once(self):
        link = "https://mega.nz/folder/MuQiVSCZ#boZ4lk8jnpHDXFyB2BhBfA"
        info = MODS.links.build_api_info_url("https://api.example.com/", link)
        self.assertEqual(
            info,
            "https://api.example.com/info?url="
            "https%3A%2F%2Fmega.nz%2Ffolder%2FMuQiVSCZ%23boZ4lk8jnpHDXFyB2BhBfA",
        )
        self.assertNotIn("#", info)
        self.assertIn("%23", info)
        download = MODS.links.build_api_download_url(
            "https://api.example.com", link, "my file & 1.mp4"
        )
        self.assertIn("&name=my%20file%20%26%201.mp4", download)
        self.assertIn("%23boZ4lk8jnpHDXFyB2BhBfA", download)

    def test_normalize_folder_single_error_and_duplicates(self):
        folder = {
            "name": "LINKDEDO",
            "files": [
                {"name": "a.mp4", "size": 100, "download": "https://api/a"},
                {"name": "b.jpg", "size": "20", "download": "https://api/b"},
                {"name": "a.mp4", "size": 100, "download": "https://api/a2"},
            ],
        }
        name, files = MODS.links.normalize_api_payload(
            folder, "https://api", "https://mega.nz/folder/X#Y"
        )
        self.assertEqual(name, "LINKDEDO")
        self.assertEqual([f["name"] for f in files], ["a.mp4", "b.jpg"])
        self.assertEqual(files[1]["size_bytes"], 20)

        single = {"name": "solo.mp4", "size": 55}
        name, files = MODS.links.normalize_api_payload(
            single, "https://api", "https://mega.nz/file/S#K"
        )
        self.assertEqual(name, "")
        self.assertEqual(len(files), 1)
        self.assertIn("/download?url=", files[0]["download_url"])
        self.assertIn("&name=solo.mp4", files[0]["download_url"])

        with self.assertRaises(MODS.links.MegaApiError):
            MODS.links.normalize_api_payload(
                {"error": "boom"}, "https://api", "https://mega.nz/file/S#K"
            )
        with self.assertRaises(MODS.links.MegaApiError):
            MODS.links.normalize_api_payload(
                {"files": []}, "https://api", "https://mega.nz/file/S#K"
            )

    def test_keys_files_and_media_helpers(self):
        links = MODS.links
        self.assertEqual(links.file_key("A.mp4", 10), links.file_key(" a.mp4 ", "10"))
        self.assertNotEqual(links.file_key("A.mp4", 10), links.file_key("A.mp4", 11))
        canonical = "https://mega.nz/folder/X#Y"
        legacy = "https://mega.nz/#F!X!Y"
        self.assertEqual(links.source_key(canonical), links.source_key(legacy))

        self.assertEqual(links.safe_filename("a/b\\c:d*e?.mp4"), "a b c d e.mp4")
        self.assertEqual(links.human_size(0), "0B")
        self.assertEqual(links.human_size(1536), "1.50KB")
        self.assertEqual(links.classify_media("movie.MP4"), "video")
        self.assertEqual(links.classify_media("photo.jpg"), "photo")
        self.assertEqual(links.classify_media("song.flac"), "audio")
        self.assertEqual(links.classify_media("archive.zip"), "document")

        a = links.with_cache_buster("https://api/download?url=x&name=f.mp4", 0)
        b = links.with_cache_buster("https://api/download?url=x&name=f.mp4", 0)
        c = links.with_cache_buster("https://api/download?url=x&name=f.mp4", 1)
        self.assertIn("&_cb=0_", a)
        self.assertIn("&_cb=1_", c)
        self.assertNotEqual(a, b)

    async def _scrape(self):
        links = MODS.links
        session = FakeSession(
            [
                FakeResponse(400, "ESID expired user session"),
                FakeResponse(503, "worker busy"),
                FakeResponse(
                    200,
                    '{"name":"Folder","files":[{"name":"a.mp4","size":12,"download":"https://api/a"}]}',
                ),
            ]
        )

        async def no_sleep(_):
            return None

        with mock.patch.object(links.asyncio, "sleep", no_sleep):
            name, files = await links.scrape_link(
                session, "https://api.example.com", "https://mega.nz/folder/X#Y", attempts=3
            )
        self.assertEqual(name, "Folder")
        self.assertEqual(files[0]["name"], "a.mp4")
        self.assertEqual(len(session.urls), 3)
        self.assertNotIn("#", session.urls[0])

    def test_scrape_link_retries_esid_and_5xx(self):
        asyncio.run(self._scrape())

    async def _scrape_fail(self):
        links = MODS.links

        async def no_sleep(_):
            return None

        session = FakeSession([FakeResponse(404, "not found")])
        with mock.patch.object(links.asyncio, "sleep", no_sleep):
            with self.assertRaises(links.MegaApiError) as ctx:
                await links.scrape_link(
                    session, "https://api", "https://mega.nz/folder/X#Y", attempts=3
                )
        self.assertIn("HTTP 404", str(ctx.exception))

    def test_scrape_link_non_retry_status_fails_fast(self):
        asyncio.run(self._scrape_fail())


class StoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.col = FakeCollection()
        self.clock = Clock()
        self.store = MODS.store.MegaQueueStore(self.col, clock=self.clock)

    def file(self, name, size=10):
        return {"name": name, "size_bytes": size, "download_url": f"https://api/{name}"}

    async def test_enqueue_dedupe_per_user_and_requeue_failed(self):
        added, skipped = await self.store.enqueue_files(1, 11, [self.file("a.mp4"), self.file("b.mp4")])
        self.assertEqual((added, skipped), (2, 0))
        added, skipped = await self.store.enqueue_files(1, 11, [self.file("a.mp4"), self.file("b.mp4")])
        self.assertEqual((added, skipped), (0, 2))
        self.assertEqual((await self.store.get_counts(1))["queued"], 2)

        item = await self.store.claim_next()
        await self.store.mark_failed(item["_id"], "network broke")
        self.assertEqual((await self.store.get_counts(1))["failed"], 1)
        self.assertEqual(await self.store.retry_failed(1), 1)
        retried = await self.col.find_one({"_id": item["_id"]})
        self.assertEqual(retried["status"], "queued")
        other = await self.store.claim_next()
        self.assertNotEqual(other["_id"], item["_id"])
        await self.store.mark_completed(other["_id"], 11, 1)
        item2 = await self.store.claim_next()
        self.assertEqual(item2["_id"], item["_id"])
        self.assertEqual(item2["status"], "active")

        added, skipped = await self.store.enqueue_files(2, 22, [self.file("a.mp4")])
        self.assertEqual((added, skipped), (1, 0))
        self.assertEqual((await self.store.get_counts(2))["queued"], 1)

    async def test_claim_order_resume_exact_item_and_status_transitions(self):
        await self.store.enqueue_files(
            1, 11, [self.file("first.mp4", 100), self.file("second.mp4", 200)]
        )
        first = await self.store.claim_next()
        second_queued = await self.col.find_one({"name": "second.mp4"})
        self.assertEqual(first["name"], "first.mp4")
        self.assertEqual(first["attempts"], 1)
        self.assertEqual(second_queued["status"], "queued")

        await self.store.reset_active()
        resumed = await self.col.find_one({"_id": first["_id"]})
        self.assertEqual(resumed["status"], "queued")
        self.assertNotIn("started_at", resumed)

        again = await self.store.claim_next()
        self.assertEqual(again["_id"], first["_id"])
        self.assertEqual(again["attempts"], 2)
        await self.store.mark_completed(first["_id"], 11, 555)
        done = await self.col.find_one({"_id": first["_id"]})
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["message_id"], 555)
        self.assertEqual(done["upload_chat_id"], 11)
        self.assertNotIn("error", done)

        second = await self.store.claim_next()
        self.assertEqual(second["name"], "second.mp4")
        await self.store.mark_failed(second["_id"], "bad")
        failed = await self.col.find_one({"_id": second["_id"]})
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"], "bad")

    async def test_list_items_pagination_and_counts(self):
        files = [self.file(f"f{i}.mp4", i + 1) for i in range(10)]
        await self.store.enqueue_files(1, 11, files)
        items, total, page = await self.store.list_items(1, "queue", 0, per_page=4)
        self.assertEqual((len(items), total, page), (4, 10, 0))
        self.assertEqual(items[0]["name"], "f0.mp4")
        items, total, page = await self.store.list_items(1, "queue", 2, per_page=4)
        self.assertEqual((len(items), total, page), (2, 10, 2))
        items, total, page = await self.store.list_items(1, "queue", 99, per_page=4)
        self.assertEqual(page, 2)
        self.assertEqual(len(items), 2)

        counts = await self.store.get_counts(1)
        self.assertEqual(counts["queued"], 10)
        self.assertEqual(counts["total"], 10)
        counts2 = await self.store.get_counts(999)
        self.assertEqual(counts2["total"], 0)

    async def test_source_failure_dedupe_and_retry(self):
        self.assertTrue(
            await self.store.enqueue_source_failure(1, 11, "https://mega.nz/folder/X#Y", "ESID")
        )
        self.assertFalse(
            await self.store.enqueue_source_failure(1, 11, "https://mega.nz/folder/X#Y", "ESID")
        )
        counts = await self.store.get_counts(1)
        self.assertEqual(counts["failed"], 1)
        self.assertEqual(await self.store.retry_failed(1), 1)
        item = await self.store.claim_next()
        self.assertEqual(item["kind"], "source")
        self.assertEqual(item["status"], "active")
        await self.store.delete_item(item["_id"])
        self.assertIsNone(await self.col.find_one({"_id": item["_id"]}))

    async def test_retry_failed_single_key(self):
        await self.store.enqueue_files(1, 11, [self.file("a.mp4"), self.file("b.mp4")])
        a = await self.store.claim_next()
        await self.store.mark_failed(a["_id"], "err a")
        b = await self.store.claim_next()
        await self.store.mark_failed(b["_id"], "err b")
        self.assertEqual(await self.store.retry_failed(1, key=a["key"]), 1)
        state_a = await self.col.find_one({"_id": a["_id"]})
        state_b = await self.col.find_one({"_id": b["_id"]})
        self.assertEqual(state_a["status"], "queued")
        self.assertEqual(state_b["status"], "failed")
        self.assertEqual(await self.store.retry_failed(1, key="missing"), 0)


class ViewTests(unittest.TestCase):
    def test_parse_callback_and_owner_actions(self):
        views = MODS.views
        self.assertEqual(views.parse_callback("megaq:123:view:queue:0"), (123, "view", ["queue", "0"]))
        self.assertEqual(views.parse_callback("megaq:123:retry:abcdef"), (123, "retry", ["abcdef"]))
        self.assertIsNone(views.parse_callback("bad"))
        self.assertIsNone(views.parse_callback("megaq:notanint:view"))
        self.assertIsNone(views.parse_callback("megaq:1"))

    def test_queue_and_failed_menu_buttons_and_text(self):
        views = MODS.views
        counts = {"queued": 2, "active": 1, "completed": 3, "failed": 1}
        queue_items = [
            {"key": "abc", "kind": "file", "name": "a&b.mp4", "size_bytes": 1024, "status": "active", "attempts": 2},
            {"key": "def", "kind": "file", "name": "c.jpg", "size_bytes": 10, "status": "queued"},
        ]
        text, rows = views.render_menu(123, "queue", 0, counts, queue_items, 2, per_page=8)
        self.assertIn("MEGA Queue Manager", text)
        self.assertIn("a&amp;b.mp4", text)
        self.assertIn("active (attempt 2)", text)
        self.assertIn("Page <code>1/1</code>", text)
        flat = [button for row in rows for button in row]
        callbacks = [cb for _, cb in flat]
        self.assertIn("megaq:123:view:queue:0", callbacks)
        self.assertIn("megaq:123:view:completed:0", callbacks)
        self.assertIn("megaq:123:view:failed:0", callbacks)
        self.assertIn("megaq:123:retryall", callbacks)
        self.assertIn("megaq:123:close", callbacks)
        for _, cb in flat:
            self.assertLessEqual(len(cb.encode()), 64)

        failed_items = [
            {"key": "badkey123456", "kind": "file", "name": "broken.mp4", "size_bytes": 0, "status": "failed", "error": "Empty download response"},
            {"key": "srckey123456", "kind": "source", "source_link": "https://mega.nz/folder/X#Y", "status": "failed", "error": "HTTP 400 ESID"},
        ]
        text, rows = views.render_menu(123, "failed", 0, counts, failed_items, 2, per_page=8)
        self.assertIn("Empty download response", text)
        self.assertIn("HTTP 400 ESID", text)
        labels = [label for row in rows for label, _ in row]
        self.assertIn("🔄 Retry Link #2", labels)
        retry_callbacks = [
            cb for row in rows for label, cb in row if "retry" in cb and "retryall" not in cb
        ]
        self.assertEqual(
            retry_callbacks,
            ["megaq:123:retry:badkey123456", "megaq:123:retry:srckey123456"],
        )

    def test_pagination_buttons(self):
        views = MODS.views
        text, rows = views.render_menu(
            999, "queue", 1, {"queued": 12}, [], 12, per_page=4
        )
        callbacks = [cb for row in rows for _, cb in row]
        self.assertIn("megaq:999:view:queue:0", callbacks)
        self.assertIn("megaq:999:view:queue:2", callbacks)
        self.assertIn("Page <code>2/3</code>", text)
        rows2 = views.render_menu(999, "queue", 2, {"queued": 12}, [], 12, per_page=4)[1]
        callbacks2 = [cb for row in rows2 for _, cb in row]
        self.assertNotIn("megaq:999:view:queue:3", callbacks2)
        self.assertIn("megaq:999:view:queue:1", callbacks2)


class FakeProcess:
    def __init__(self, cmd, writer):
        self.cmd = cmd
        self.writer = writer
        self.returncode = None
        self.killed = False

    async def communicate(self):
        result = self.writer(self.cmd)
        if isinstance(result, tuple):
            self.returncode, stderr = result
        else:
            self.returncode, stderr = 0, b""
        return b"", stderr

    def kill(self):
        self.killed = True

    async def wait(self):
        return self.returncode


class WorkerTests(unittest.IsolatedAsyncioTestCase):
    async def _wait(self, predicate, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.01)
        self.fail("condition was not met in time")

    async def test_worker_processes_sequentially_and_retry_continues(self):
        col = FakeCollection()
        store = MODS.store.MegaQueueStore(col, clock=Clock())
        await store.enqueue_files(
            1,
            11,
            [
                {"name": "1.mp4", "size_bytes": 10, "download_url": "https://api/1"},
                {"name": "2.mp4", "size_bytes": 10, "download_url": "https://api/2"},
                {"name": "3.mp4", "size_bytes": 10, "download_url": "https://api/3"},
            ],
        )
        processed = []
        active = 0
        max_active = 0

        async def processor(item):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02)
            processed.append(item["name"])
            active -= 1
            if item["name"] == "2.mp4" and item.get("attempts", 0) == 1:
                raise RuntimeError("temporary failure")
            await store.mark_completed(item["_id"], 11, len(processed))

        worker = MODS.worker.MegaQueueWorker(store, processor, poll_interval=0.05)
        await worker.start()
        try:
            await self._wait(
                lambda: col.find({}) is not None
                and (
                    lambda docs: len([d for d in docs if d["status"] == "completed"]) == 2
                    and len([d for d in docs if d["status"] == "failed"]) == 1
                )(list(col.docs.values()))
            )
            self.assertEqual(processed, ["1.mp4", "2.mp4", "3.mp4"])
            self.assertEqual(max_active, 1)
            counts = await store.get_counts(1)
            self.assertEqual(counts["completed"], 2)
            self.assertEqual(counts["failed"], 1)

            self.assertEqual(await store.retry_failed(1), 1)
            worker.wake()
            await self._wait(
                lambda: len([d for d in col.docs.values() if d["status"] == "completed"]) == 3
            )
            self.assertEqual(processed[-1], "2.mp4")
            self.assertEqual((await store.get_counts(1))["failed"], 0)
        finally:
            await worker.stop()

    async def test_worker_cancel_requeues_active_item(self):
        col = FakeCollection()
        store = MODS.store.MegaQueueStore(col, clock=Clock())
        await store.enqueue_files(
            1, 11, [{"name": "hold.mp4", "size_bytes": 1, "download_url": "https://api/x"}]
        )
        started = asyncio.Event()

        async def processor(_):
            started.set()
            await asyncio.Event().wait()

        worker = MODS.worker.MegaQueueWorker(store, processor, poll_interval=0.05)
        await worker.start()
        await asyncio.wait_for(started.wait(), timeout=1.0)
        await worker.stop()
        doc = next(iter(col.docs.values()))
        self.assertEqual(doc["status"], "queued")
        self.assertNotIn("started_at", doc)

    async def test_download_retries_with_fresh_cache_buster_and_validates_size(self):
        worker = MODS.worker
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "file.mp4"
            calls = []

            def writer(cmd):
                dest_dir = cmd[cmd.index("--dir") + 1]
                out = cmd[cmd.index("--out") + 1]
                url = cmd[-1]
                calls.append(url)
                target = Path(dest_dir) / out
                if len(calls) == 1:
                    target.write_bytes(b"12345")
                else:
                    target.write_bytes(b"1234567890")
                return 0, b""

            async def fake_exec(*cmd, **kwargs):
                return FakeProcess(list(cmd), writer)

            async def no_sleep(_):
                return None

            with mock.patch.object(
                worker.asyncio, "create_subprocess_exec", fake_exec
            ):
                result = await worker.download_file_aria2(
                    "https://api/download?url=x&name=file.mp4",
                    str(dest),
                    expected_size=10,
                    attempts=3,
                    sleep=no_sleep,
                )
            self.assertEqual(result, str(dest))
            self.assertEqual(dest.read_bytes(), b"1234567890")
            self.assertEqual(len(calls), 2)
            self.assertNotEqual(calls[0], calls[1])
            self.assertIn("_cb=", calls[0])
            self.assertIn("_cb=", calls[1])

    async def test_download_rejects_empty_and_incomplete_after_all_attempts(self):
        worker = MODS.worker

        async def no_sleep(_):
            return None

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "empty.mp4"

            def empty_writer(cmd):
                target = Path(cmd[cmd.index("--dir") + 1]) / cmd[cmd.index("--out") + 1]
                target.write_bytes(b"")
                return 0, b""

            async def fake_exec(*cmd, **kwargs):
                return FakeProcess(list(cmd), empty_writer)

            with mock.patch.object(worker.asyncio, "create_subprocess_exec", fake_exec):
                with self.assertRaises(RuntimeError) as ctx:
                    await worker.download_file_aria2(
                        "https://api/download?name=empty.mp4",
                        str(dest),
                        expected_size=10,
                        attempts=2,
                        sleep=no_sleep,
                    )
            self.assertIn("Empty download response", str(ctx.exception))

            dest2 = Path(tmp) / "partial.mp4"

            def partial_writer(cmd):
                target = Path(cmd[cmd.index("--dir") + 1]) / cmd[cmd.index("--out") + 1]
                target.write_bytes(b"12345")
                return 0, b""

            async def fake_exec2(*cmd, **kwargs):
                return FakeProcess(list(cmd), partial_writer)

            with mock.patch.object(worker.asyncio, "create_subprocess_exec", fake_exec2):
                with self.assertRaises(RuntimeError) as ctx:
                    await worker.download_file_aria2(
                        "https://api/download?name=partial.mp4",
                        str(dest2),
                        expected_size=10,
                        attempts=2,
                        sleep=no_sleep,
                    )
            self.assertIn("Incomplete aria2 download (5/10 bytes)", str(ctx.exception))
            self.assertFalse(dest2.exists())

    async def test_download_nonzero_exit_is_error(self):
        worker = MODS.worker

        async def no_sleep(_):
            return None

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "fail.mp4"

            def writer(cmd):
                return 1, b"boom"

            async def fake_exec(*cmd, **kwargs):
                return FakeProcess(list(cmd), writer)

            with mock.patch.object(worker.asyncio, "create_subprocess_exec", fake_exec):
                with self.assertRaises(RuntimeError) as ctx:
                    await worker.download_file_aria2(
                        "https://api/download?name=fail.mp4",
                        str(dest),
                        expected_size=1,
                        attempts=1,
                        sleep=no_sleep,
                    )
            self.assertIn("aria2c failed (exit 1)", str(ctx.exception))
            self.assertIn("boom", str(ctx.exception))
            self.assertFalse(dest.exists())

    def test_aria2_command_and_caption(self):
        cmd = MODS.worker.build_aria2_command("aria2c", "/tmp/d", "f.mp4", "https://api/x")
        self.assertEqual(cmd[0], "aria2c")
        self.assertIn("--dir", cmd)
        self.assertIn("--out", cmd)
        self.assertIn("--max-tries=1", cmd)
        self.assertEqual(cmd[-1], "https://api/x")
        caption = MODS.worker.build_caption("a&b.mp4", 1024, "https://mega.nz/file/X#Y")
        self.assertIn("a&amp;b.mp4", caption)
        self.assertIn("1.00KB", caption)
        self.assertIn("https://mega.nz/file/X#Y", caption)


class ManifestAndRuntimeTests(unittest.TestCase):
    def test_manifest_matches_runtime_defaults_and_handlers(self):
        data = yaml.safe_load((PLUGIN_DIR / "wzml_plugin.yml").read_text(encoding="utf-8"))
        self.assertEqual(data["name"], "mega_queue")
        self.assertEqual(data["entry"], "mega_queue.py")
        commands = {c["name"]: c for c in data["commands"]}
        self.assertEqual(set(commands), {"mega", "megaqueue"})
        self.assertEqual(commands["mega"]["handler"], "mega_command")
        self.assertIn("megadl", commands["mega"]["aliases"])
        self.assertEqual(commands["megaqueue"]["handler"], "megaqueue_command")
        self.assertIn("megamenu", commands["megaqueue"]["aliases"])
        callbacks = data["callbacks"]
        self.assertEqual(callbacks[0]["handler"], "mega_queue_callback")
        self.assertIsNotNone(re.match(callbacks[0]["pattern"], "megaq:1:close"))
        for key, expected in MODS.runtime.DEFAULT_SETTINGS.items():
            self.assertEqual(data["config_schema"][key]["default"], expected)

    def test_normalize_settings_bounds(self):
        settings = MODS.runtime.normalize_settings(
            {
                "api_base": "https://api.example.com/",
                "api_attempts": "0",
                "aria2_attempts": "99",
                "download_timeout": "5",
            }
        )
        self.assertEqual(settings["api_base"], "https://api.example.com")
        self.assertEqual(settings["api_attempts"], 1)
        self.assertEqual(settings["aria2_attempts"], 99)
        self.assertEqual(settings["download_timeout"], 30)


class FakeMessage:
    def __init__(self, text="", user_id=42, chat_id=42, reply=None):
        self.text = text
        self.caption = None
        self.from_user = SimpleNamespace(id=user_id)
        self.chat = SimpleNamespace(id=chat_id)
        self.reply_to_message = reply
        self.id = 1
        self.buttons = None


class FakeQuery:
    def __init__(self, data, user_id=42, message=None):
        self.data = data
        self.from_user = SimpleNamespace(id=user_id)
        self.message = message or FakeMessage()
        self.answers = []

    async def answer(self, text=None, show_alert=False):
        self.answers.append((text, show_alert))


class FakeWorker:
    def __init__(self, store, processor):
        self.store = store
        self.processor = processor
        self.is_running = False
        self.started = 0
        self.stopped = 0
        self.wakes = 0

    async def start(self):
        self.started += 1
        self.is_running = True

    async def stop(self):
        self.stopped += 1
        self.is_running = False

    def wake(self):
        self.wakes += 1


class FakeRuntime:
    def __init__(self, store, settings):
        self.store = store
        self.settings = MODS.runtime.normalize_settings(settings)
        self.closed = False

    def update_settings(self, settings):
        self.settings = MODS.runtime.normalize_settings(settings)

    async def get_session(self):
        return object()

    async def process(self, item):
        return None

    async def close(self):
        self.closed = True


class ZEntryTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        import logging

        cls._saved = {}
        cls.sent = []
        cls.edits = []
        cls.deleted = []

        def set_mod(name, mod):
            cls._saved[name] = sys.modules.get(name)
            sys.modules[name] = mod

        bot = types.ModuleType("bot")
        bot.__path__ = []
        bot.LOGGER = logging.getLogger("mega_queue_test")
        pyrogram = types.ModuleType("pyrogram")
        pyrogram.__path__ = []
        pyrogram_types = types.ModuleType("pyrogram.types")

        class InlineKeyboardButton:
            def __init__(self, text, callback_data=None):
                self.text = text
                self.callback_data = callback_data

        class InlineKeyboardMarkup:
            def __init__(self, inline_keyboard):
                self.inline_keyboard = inline_keyboard

        pyrogram_types.InlineKeyboardButton = InlineKeyboardButton
        pyrogram_types.InlineKeyboardMarkup = InlineKeyboardMarkup
        pyrogram.types = pyrogram_types
        set_mod("pyrogram", pyrogram)
        set_mod("pyrogram.types", pyrogram_types)
        core = types.ModuleType("bot.core")
        core.__path__ = []
        config_manager = types.ModuleType("bot.core.config_manager")
        config_manager.Config = SimpleNamespace(BOT_TOKEN="123:token")
        plugin_manager = types.ModuleType("bot.core.plugin_manager")

        class StubPluginBase:
            manifest = None
            bot = None
            config = {}

            async def on_load(self):
                return True

            async def on_unload(self):
                return True

            async def on_configure(self, config):
                return True

        cls.manager = SimpleNamespace(
            config={}, effective_config=lambda name: dict(cls.manager.config)
        )
        plugin_manager.PluginBase = StubPluginBase
        plugin_manager.get_plugin_manager = lambda: cls.manager
        tg_client = types.ModuleType("bot.core.tg_client")

        class StubTgClient:
            PARTITION = "p_test"
            bot = object()

        tg_client.TgClient = StubTgClient
        tg_client.db_partition_id = lambda _bot_id: "p_test"
        helper = types.ModuleType("bot.helper")
        helper.__path__ = []
        ext_utils = types.ModuleType("bot.helper.ext_utils")
        ext_utils.__path__ = []
        bot_utils = types.ModuleType("bot.helper.ext_utils.bot_utils")
        bot_utils.new_task = lambda func: func
        db_handler = types.ModuleType("bot.helper.ext_utils.db_handler")
        cls.database = SimpleNamespace(db=None)
        db_handler.database = cls.database
        tg_helper = types.ModuleType("bot.helper.telegram_helper")
        tg_helper.__path__ = []
        message_utils = types.ModuleType("bot.helper.telegram_helper.message_utils")

        async def send_message(message, text, buttons=None, **kwargs):
            msg = FakeMessage(text=text)
            msg.buttons = buttons
            cls.sent.append(msg)
            return msg

        async def edit_message(message, text, buttons=None, **kwargs):
            message.text = text
            message.buttons = buttons
            cls.edits.append(message)
            return message

        async def delete_message(message):
            cls.deleted.append(message)

        message_utils.send_message = send_message
        message_utils.edit_message = edit_message
        message_utils.delete_message = delete_message

        bot.core = core
        core.config_manager = config_manager
        core.plugin_manager = plugin_manager
        core.tg_client = tg_client
        bot.helper = helper
        helper.ext_utils = ext_utils
        helper.telegram_helper = tg_helper
        ext_utils.bot_utils = bot_utils
        ext_utils.db_handler = db_handler
        tg_helper.message_utils = message_utils

        set_mod("bot", bot)
        set_mod("bot.core", core)
        set_mod("bot.core.config_manager", config_manager)
        set_mod("bot.core.plugin_manager", plugin_manager)
        set_mod("bot.core.tg_client", tg_client)
        set_mod("bot.helper", helper)
        set_mod("bot.helper.ext_utils", ext_utils)
        set_mod("bot.helper.ext_utils.bot_utils", bot_utils)
        set_mod("bot.helper.ext_utils.db_handler", db_handler)
        set_mod("bot.helper.telegram_helper", tg_helper)
        set_mod("bot.helper.telegram_helper.message_utils", message_utils)
        cls.entry = importlib.import_module("wzplugins.mega_queue.mega_queue")
        cls.entry._store = None
        cls.entry._runtime = None
        cls.entry._worker = None

    @classmethod
    def tearDownClass(cls):
        entry = cls.entry
        entry._store = entry._runtime = entry._worker = None
        pkg = sys.modules.get("wzplugins.mega_queue")
        if pkg is not None and hasattr(pkg, "mega_queue"):
            delattr(pkg, "mega_queue")
        sys.modules.pop("wzplugins.mega_queue.mega_queue", None)
        for name, old in cls._saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old

    def setUp(self):
        self.entry = type(self).entry
        self.col = FakeCollection()
        self.clock = Clock()
        self.store = MODS.store.MegaQueueStore(self.col, clock=self.clock)
        self.database.db = SimpleNamespace(mega_queue={"p_test": self.col})
        self.manager.config = {
            "api_base": "https://api.example.com",
            "api_attempts": 1,
            "aria2_attempts": 2,
            "download_timeout": 60,
        }
        self.entry._store = None
        self.entry._runtime = None
        self.entry._worker = None
        type(self).sent.clear()
        type(self).edits.clear()
        type(self).deleted.clear()
        self.patchers = [
            mock.patch.object(self.entry, "MegaQueueWorker", FakeWorker),
            mock.patch.object(self.entry, "MegaRuntime", FakeRuntime),
            mock.patch.object(
                self.entry, "get_plugin_manager", lambda: self.manager
            ),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self._reset_entry)

    def _reset_entry(self):
        worker = self.entry._worker
        if worker is not None:
            worker.is_running = False
        self.entry._store = None
        self.entry._runtime = None
        self.entry._worker = None

    def _scrape_map(self, mapping):
        calls = []

        async def fake_scrape(session, api_base, link, attempts=3, timeout=45):
            calls.append((api_base, link, attempts))
            result = mapping.get(link)
            if isinstance(result, Exception):
                raise result
            if result is None:
                raise MODS.links.MegaApiError("unknown link")
            return result

        return fake_scrape, calls

    async def test_plugin_lifecycle_load_configure_unload(self):
        plugin = self.entry.MegaQueuePlugin()
        plugin.config = {"aria2_attempts": 2}
        self.assertTrue(await plugin.on_load())
        self.assertIsNotNone(self.entry._worker)
        self.assertEqual(self.entry._runtime.settings["aria2_attempts"], 2)
        self.assertTrue(self.entry._worker.is_running)
        await plugin.on_configure({"api_attempts": 5})
        self.assertEqual(self.entry._runtime.settings["api_attempts"], 5)
        runtime = self.entry._runtime
        worker = self.entry._worker
        self.assertTrue(await plugin.on_unload())
        self.assertIsNone(self.entry._worker)
        self.assertIsNone(self.entry._runtime)
        self.assertTrue(runtime.closed)
        self.assertEqual(worker.stopped, 1)

        self.assertTrue(await plugin.on_enable())
        self.assertIsNotNone(self.entry._worker)
        self.assertTrue(self.entry._worker.is_running)
        enabled_runtime = self.entry._runtime
        enabled_worker = self.entry._worker
        self.assertTrue(await plugin.on_disable())
        self.assertIsNone(self.entry._worker)
        self.assertIsNone(self.entry._runtime)
        self.assertTrue(enabled_runtime.closed)
        self.assertEqual(enabled_worker.stopped, 1)

    async def test_mega_command_scrapes_multiple_dedupes_and_menu(self):
        link_a = "https://mega.nz/folder/AAA#KEY1"
        link_b = "https://mega.nz/folder/BBB#KEY2"
        fake_scrape, calls = self._scrape_map(
            {
                link_a: (
                    "Folder A",
                    [{"name": "a.mp4", "size_bytes": 100, "download_url": "https://api/a"}],
                ),
                link_b: (
                    "Folder B",
                    [{"name": "b.mp4", "size_bytes": 200, "download_url": "https://api/b"}],
                ),
            }
        )
        message = FakeMessage(
            f"/mega {link_a} https://example.com/nope https://mega.nz/folder/AAA#KEY1 {link_b}"
        )
        with mock.patch.object(self.entry, "scrape_link", fake_scrape):
            await self.entry.mega_command(None, message)
        self.assertEqual([link for _, link, _ in calls], [link_a, link_b])
        self.assertTrue(type(self).edits)
        final_text = type(self).edits[-1].text
        self.assertIn("Links scraped</b> → <code>2/2</code>", final_text)
        self.assertIn("Files queued</b> → <code>2</code>", final_text)
        self.assertIn("Duplicates skipped</b> → <code>0</code>", final_text)
        self.assertIn("Failed links</b> → <code>0</code>", final_text)
        self.assertIn("MEGA Queue Manager", final_text)
        self.assertIsNotNone(type(self).edits[-1].buttons)
        counts = await self.store.get_counts(42)
        self.assertEqual(counts["queued"], 2)
        worker = self.entry._worker
        self.assertGreaterEqual(worker.wakes, 1)

        with mock.patch.object(self.entry, "scrape_link", fake_scrape):
            await self.entry.mega_command(None, message)
        final_text2 = type(self).edits[-1].text
        self.assertIn("Files queued</b> → <code>0</code>", final_text2)
        self.assertIn("Duplicates skipped</b> → <code>2</code>", final_text2)
        self.assertEqual((await self.store.get_counts(42))["queued"], 2)

    async def test_mega_command_no_links_reply_source_and_usage(self):
        fake_scrape, calls = self._scrape_map({})
        with mock.patch.object(self.entry, "scrape_link", fake_scrape):
            await self.entry.mega_command(None, FakeMessage("/mega"))
        joined = "\n".join(msg.text for msg in type(self).sent)
        self.assertIn("Send MEGA link(s)", joined)
        self.assertIn("MEGA Queue Manager", joined)
        self.assertEqual(calls, [])

        await self.entry.mega_command(None, FakeMessage("/mega not-a-link"))
        self.assertIn("No valid MEGA link found", type(self).sent[-1].text)

        link = "https://mega.nz/file/REPLY#KK"
        fake_scrape, calls = self._scrape_map(
            {
                link: (
                    "",
                    [{"name": "reply.mp4", "size_bytes": 5, "download_url": "https://api/r"}],
                )
            }
        )
        reply = FakeMessage(f"please take {link}")
        with mock.patch.object(self.entry, "scrape_link", fake_scrape):
            await self.entry.mega_command(None, FakeMessage("/mega", reply=reply))
        self.assertEqual([c[1] for c in calls], [link])
        self.assertEqual((await self.store.get_counts(42))["queued"], 1)

    async def test_failed_source_and_callback_retry_ownership(self):
        link_c = "https://mega.nz/folder/CCC#KEY3"
        fake_scrape, _ = self._scrape_map(
            {link_c: MODS.links.MegaApiError("HTTP 400 ESID")}
        )
        with mock.patch.object(self.entry, "scrape_link", fake_scrape):
            await self.entry.mega_command(None, FakeMessage(f"/mega {link_c}"))
        final_text = type(self).edits[-1].text
        self.assertIn("Failed links</b> → <code>1</code>", final_text)
        counts = await self.store.get_counts(42)
        self.assertEqual(counts["failed"], 1)
        doc = next(d for d in self.col.docs.values() if d["kind"] == "source")
        self.assertEqual(doc["source_link"], link_c)

        wrong = FakeQuery("megaq:42:view:failed:0", user_id=999)
        await self.entry.mega_queue_callback(None, wrong)
        self.assertEqual(wrong.answers[0][0], "This MEGA queue menu is not yours.")
        self.assertTrue(wrong.answers[0][1])
        self.assertEqual(len(type(self).edits), 1)

        query = FakeQuery("megaq:42:view:failed:0", message=FakeMessage())
        await self.entry.mega_queue_callback(None, query)
        failed_view = type(self).edits[-1]
        self.assertIn("HTTP 400 ESID", failed_view.text)
        labels = [
            btn.text
            for row in failed_view.buttons.inline_keyboard
            for btn in row
        ]
        self.assertTrue(any("Retry Link #1" in label for label in labels))
        retry_data = f"megaq:42:retry:{doc['key']}"
        retry_query = FakeQuery(retry_data, message=FakeMessage())
        await self.entry.mega_queue_callback(None, retry_query)
        self.assertEqual((await self.store.get_counts(42))["failed"], 0)
        self.assertEqual((await self.store.get_counts(42))["queued"], 1)
        self.assertEqual(retry_query.answers[-1][0], "Retrying failed item…")
        self.assertIn("MEGA Queue Manager", type(self).edits[-1].text)

    async def test_retry_all_and_close_callbacks(self):
        await self.store.enqueue_files(
            42,
            42,
            [
                {"name": "x.mp4", "size_bytes": 1, "download_url": "https://api/x"},
                {"name": "y.mp4", "size_bytes": 2, "download_url": "https://api/y"},
            ],
        )
        first = await self.store.claim_next()
        await self.store.mark_failed(first["_id"], "err x")
        second = await self.store.claim_next()
        await self.store.mark_failed(second["_id"], "err y")
        query = FakeQuery("megaq:42:retryall")
        await self.entry.mega_queue_callback(None, query)
        self.assertEqual(query.answers[-1][0], "Retried 2 failed item(s)")
        counts = await self.store.get_counts(42)
        self.assertEqual((counts["failed"], counts["queued"]), (0, 2))

        edits_before = len(type(self).edits)
        close_query = FakeQuery("megaq:42:close")
        await self.entry.mega_queue_callback(None, close_query)
        self.assertEqual(close_query.answers[-1][0], "Closed")
        self.assertEqual(len(type(self).deleted), 1)
        self.assertEqual(len(type(self).edits), edits_before)

    async def test_megaqueue_command_view_selection(self):
        await self.store.enqueue_files(
            42,
            42,
            [{"name": "a.mp4", "size_bytes": 10, "download_url": "https://api/a"}],
        )
        item = await self.store.claim_next()
        await self.store.mark_completed(item["_id"], 42, 7)
        await self.entry.megaqueue_command(None, FakeMessage("/megaqueue completed"))
        sent = type(self).sent[-1]
        self.assertIn("Completed", sent.text)
        self.assertIn("a.mp4", sent.text)
        self.assertIsNotNone(sent.buttons)
        await self.entry.megaqueue_command(None, FakeMessage("/megaqueue weird"))
        self.assertIn("Queue", type(self).sent[-1].text)


if __name__ == "__main__":
    unittest.main()
