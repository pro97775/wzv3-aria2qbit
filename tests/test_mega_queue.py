import asyncio
import importlib.util
import json
import logging
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = ROOT / "wzv3" / "plugins" / "mega_queue"


def _load_modules():
    pkg_name = "mega_queue_test_pkg"
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [str(PLUGIN_DIR)]
    sys.modules[pkg_name] = pkg

    links_spec = importlib.util.spec_from_file_location(
        f"{pkg_name}.links", PLUGIN_DIR / "links.py"
    )
    links = importlib.util.module_from_spec(links_spec)
    sys.modules[links_spec.name] = links
    links_spec.loader.exec_module(links)

    saved = {}

    def put_module(name, module):
        saved.setdefault(name, sys.modules.get(name))
        sys.modules[name] = module

    bot_mod = types.ModuleType("bot")
    bot_mod.LOGGER = logging.getLogger("mega_queue_test")
    put_module("bot", bot_mod)

    for name in (
        "bot.core",
        "bot.helper",
        "bot.helper.ext_utils",
        "bot.helper.telegram_helper",
    ):
        parent = types.ModuleType(name)
        parent.__path__ = []
        put_module(name, parent)

    plugin_manager_mod = types.ModuleType("bot.core.plugin_manager")

    class FakePluginManager:
        def effective_config(self, name):
            return {}

    plugin_manager_mod.get_plugin_manager = lambda: FakePluginManager()
    put_module("bot.core.plugin_manager", plugin_manager_mod)

    bot_utils_mod = types.ModuleType("bot.helper.ext_utils.bot_utils")
    bot_utils_mod.new_task = lambda func: func
    put_module("bot.helper.ext_utils.bot_utils", bot_utils_mod)

    message_utils_mod = types.ModuleType("bot.helper.telegram_helper.message_utils")

    async def _unpatched(*args, **kwargs):
        raise AssertionError("message helper was not patched in test")

    for name in ("delete_message", "edit_message", "send_file", "send_message"):
        setattr(message_utils_mod, name, _unpatched)
    put_module("bot.helper.telegram_helper.message_utils", message_utils_mod)

    try:
        entry_spec = importlib.util.spec_from_file_location(
            f"{pkg_name}.mega_queue", PLUGIN_DIR / "mega_queue.py"
        )
        entry = importlib.util.module_from_spec(entry_spec)
        sys.modules[entry_spec.name] = entry
        entry_spec.loader.exec_module(entry)
    finally:
        for name, module in saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module
    return SimpleNamespace(links=links, entry=entry)


MODS = _load_modules()


class FakeResponse:
    def __init__(self, status, body):
        self.status = status
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self):
        return self.body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.urls = []

    def get(self, url, timeout=None):
        self.urls.append(url)
        return self.responses.pop(0)


class LinkTests(unittest.TestCase):
    def test_extract_mega_links_normalizes_dedupes_and_skips_other_links(self):
        links = MODS.links
        text = (
            "folder https://mega.nz/folder/AbC#Key1 "
            "file https://mega.nz/file/XyZ#K2 "
            "other https://example.com/file/no "
            "dup https://mega.nz/folder/AbC%23Key1 "
            "legacy https://mega.nz/#F!Fld!LegacyKey "
            "legacyfile https://mega.nz/#!Fil!FileKey"
        )
        self.assertEqual(
            links.extract_mega_links(text),
            [
                "https://mega.nz/folder/AbC#Key1",
                "https://mega.nz/file/XyZ#K2",
                "https://mega.nz/folder/Fld#LegacyKey",
                "https://mega.nz/file/Fil#FileKey",
            ],
        )
        self.assertEqual(links.extract_mega_links("no links here"), [])

    def test_api_urls_encode_hash(self):
        links = MODS.links
        url = links.build_api_info_url(
            "https://api.example.com/", "https://mega.nz/folder/AbC#Key"
        )
        self.assertNotIn("#", url)
        self.assertIn("%23", url)
        self.assertTrue(url.startswith("https://api.example.com/info?url="))

        download = links.build_api_download_url(
            "https://api.example.com/",
            "https://mega.nz/folder/AbC#Key",
            "a b.mp4",
        )
        self.assertEqual(
            download,
            "https://api.example.com/download?url="
            "https%3A%2F%2Fmega.nz%2Ffolder%2FAbC%23Key&name=a%20b.mp4",
        )

    def test_normalize_payload_keeps_only_video_files(self):
        links = MODS.links
        payload = {
            "name": "Folder",
            "files": [
                {"name": "a.mp4", "size": 12, "download": "https://api/a"},
                {"name": "b.mkv", "size": 20, "download": "https://api/b"},
                {"name": "poster.jpg", "size": 3, "download": "https://api/j"},
                {"name": "notes.txt", "size": 1, "download": "https://api/t"},
            ],
        }
        folder, files = links.normalize_api_payload(
            payload, "https://api.example.com", "https://mega.nz/folder/X#Y"
        )
        self.assertEqual(folder, "Folder")
        self.assertEqual([f["name"] for f in files], ["a.mp4", "b.mkv"])

    def test_normalize_payload_rejects_empty_and_non_video(self):
        links = MODS.links
        with self.assertRaises(links.MegaApiError) as ctx:
            links.normalize_api_payload(
                {"files": []}, "https://api", "https://mega.nz/folder/X#Y"
            )
        self.assertIn("No downloadable files", str(ctx.exception))

        with self.assertRaises(links.MegaApiError) as ctx:
            links.normalize_api_payload(
                {"files": [{"name": "poster.jpg", "size": 3}]},
                "https://api",
                "https://mega.nz/folder/X#Y",
            )
        self.assertIn("No video files", str(ctx.exception))

    def test_normalize_payload_builds_missing_download_url(self):
        links = MODS.links
        _, files = links.normalize_api_payload(
            {"files": [{"name": "a b.mp4", "size": 5}]},
            "https://api.example.com/",
            "https://mega.nz/folder/X#Y",
        )
        self.assertEqual(
            files[0]["download_url"],
            "https://api.example.com/download?url="
            "https%3A%2F%2Fmega.nz%2Ffolder%2FX%23Y&name=a%20b.mp4",
        )

    def test_build_links_txt_is_deduplicated_urls_one_per_line(self):
        links = MODS.links
        content = links.build_links_txt(
            [
                {"name": "a.mp4", "download_url": "https://api/a"},
                {"name": "dup.mp4", "download_url": "https://api/a"},
                {"name": "empty.mp4", "download_url": ""},
                {"name": "c.mp4", "download_url": "https://api/c"},
            ]
        )
        self.assertEqual(content, "https://api/a\nhttps://api/c\n")
        self.assertEqual(links.build_links_txt([]), "")

    async def _scrape(self):
        links = MODS.links
        session = FakeSession(
            [
                FakeResponse(400, "ESID expired user session"),
                FakeResponse(503, "worker busy"),
                FakeResponse(
                    200,
                    json.dumps(
                        {
                            "name": "Folder",
                            "files": [
                                {"name": "a.mp4", "size": 12, "download": "https://api/a"},
                                {"name": "poster.jpg", "size": 3, "download": "https://api/j"},
                            ],
                        }
                    ),
                ),
            ]
        )

        async def no_sleep(_):
            return None

        with mock.patch.object(links.asyncio, "sleep", no_sleep):
            name, files = await links.scrape_link(
                session,
                "https://api.example.com",
                "https://mega.nz/folder/X#Y",
                attempts=3,
            )
        self.assertEqual(name, "Folder")
        self.assertEqual([f["name"] for f in files], ["a.mp4"])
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
                    session,
                    "https://api",
                    "https://mega.nz/folder/X#Y",
                    attempts=3,
                )
        self.assertIn("HTTP 404", str(ctx.exception))
        self.assertEqual(len(session.urls), 1)

    def test_scrape_link_non_retry_status_fails_fast(self):
        asyncio.run(self._scrape_fail())


class SettingsTests(unittest.TestCase):
    def test_normalize_settings_defaults_and_bounds(self):
        entry = MODS.entry
        self.assertEqual(
            entry.normalize_settings(
                {"api_base": "https://api.example.com/", "api_attempts": "5"}
            ),
            {"api_base": "https://api.example.com", "api_attempts": 5},
        )
        self.assertEqual(
            entry.normalize_settings({"api_attempts": "bad"}),
            {"api_base": MODS.links.DEFAULT_API_BASE, "api_attempts": 3},
        )


class Recorder:
    def __init__(self):
        self.sent = []
        self.edited = []
        self.deleted = []
        self.files = []

    async def send_message(self, message, text, **kwargs):
        self.sent.append({"message": message, "text": text, "options": kwargs})
        return SimpleNamespace(id=len(self.sent))

    async def edit_message(self, status, text, *args, **kwargs):
        self.edited.append({"status": status, "text": text, "options": kwargs})

    async def delete_message(self, status, *args, **kwargs):
        self.deleted.append(status)

    async def send_file(self, message, path, **kwargs):
        path = Path(path)
        self.files.append(
            {
                "path": path,
                "content": path.read_text(encoding="utf-8"),
                "caption": kwargs.get("caption", ""),
            }
        )
        return SimpleNamespace(id=100 + len(self.files))


class CommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.entry = MODS.entry
        self.rec = Recorder()
        self.patchers = [
            mock.patch.object(self.entry, "send_message", self.rec.send_message),
            mock.patch.object(self.entry, "edit_message", self.rec.edit_message),
            mock.patch.object(self.entry, "delete_message", self.rec.delete_message),
            mock.patch.object(self.entry, "send_file", self.rec.send_file),
            mock.patch.object(
                self.entry,
                "_effective_settings",
                return_value={"api_base": "https://api.test", "api_attempts": 3},
            ),
        ]
        for patcher in self.patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def message(self, text):
        return SimpleNamespace(
            id=7,
            text=text,
            chat=SimpleNamespace(id=1234),
            reply_to_message=None,
        )

    async def test_command_sends_txt_with_deduplicated_video_links(self):
        captured = {}

        async def fake_scrape(links, settings):
            captured["links"] = links
            captured["settings"] = settings
            return (
                1,
                [
                    {"name": "a.mp4", "download_url": "https://api/a"},
                    {"name": "a-copy.mp4", "download_url": "https://api/a"},
                    {"name": "b.mkv", "download_url": "https://api/b"},
                ],
                [],
            )

        with mock.patch.object(self.entry, "_scrape_links", fake_scrape):
            await self.entry.mega_command(
                None, self.message("/mega https://mega.nz/folder/AbC#Key")
            )

        self.assertEqual(captured["links"], ["https://mega.nz/folder/AbC#Key"])
        self.assertEqual(captured["settings"]["api_base"], "https://api.test")
        self.assertEqual(len(self.rec.sent), 1)
        self.assertEqual(len(self.rec.files), 1)
        sent_file = self.rec.files[0]
        self.assertEqual(sent_file["content"], "https://api/a\nhttps://api/b\n")
        self.assertIn("Video links</b> → <code>2</code>", sent_file["caption"])
        self.assertIn("Links scraped</b> → <code>1/1</code>", sent_file["caption"])
        self.assertEqual(sent_file["path"].name, "mega_video_links.txt")
        self.assertFalse(sent_file["path"].exists())
        self.assertEqual(len(self.rec.edited), 0)
        self.assertEqual(len(self.rec.deleted), 1)

    async def test_command_sends_partial_txt_and_reports_failed_source(self):
        async def fake_scrape(links, settings):
            return (
                1,
                [{"name": "a.mp4", "download_url": "https://api/a"}],
                [
                    (
                        "https://mega.nz/folder/B#C",
                        "No video files found in MEGA API response",
                    )
                ],
            )

        with mock.patch.object(self.entry, "_scrape_links", fake_scrape):
            await self.entry.mega_command(
                None,
                self.message(
                    "/mega https://mega.nz/folder/AbC#Key https://mega.nz/folder/B#C"
                ),
            )

        self.assertEqual(len(self.rec.files), 1)
        self.assertEqual(self.rec.files[0]["content"], "https://api/a\n")
        caption = self.rec.files[0]["caption"]
        self.assertIn("Failed links</b> → <code>1</code>", caption)
        self.assertIn("No video files found", caption)
        self.assertEqual(len(self.rec.deleted), 1)

    async def test_command_reports_when_no_video_links_found(self):
        async def fake_scrape(links, settings):
            return (
                0,
                [],
                [
                    (
                        "https://mega.nz/folder/B#C",
                        "No video files found in MEGA API response",
                    )
                ],
            )

        with mock.patch.object(self.entry, "_scrape_links", fake_scrape):
            await self.entry.mega_command(
                None, self.message("/mega https://mega.nz/folder/B#C")
            )

        self.assertEqual(len(self.rec.files), 0)
        self.assertEqual(len(self.rec.edited), 1)
        status_text = self.rec.edited[0]["text"]
        self.assertIn("No video links could be scraped", status_text)
        self.assertIn("https://mega.nz/folder/B#C", status_text)
        self.assertIn("No video files found", status_text)
        self.assertEqual(len(self.rec.deleted), 0)

    async def test_command_reports_txt_send_failure(self):
        async def fake_scrape(links, settings):
            return 1, [{"name": "a.mp4", "download_url": "https://api/a"}], []

        async def fail_send(*args, **kwargs):
            return "Telegram upload rejected"

        with mock.patch.object(
            self.entry, "_scrape_links", fake_scrape
        ), mock.patch.object(self.entry, "send_file", fail_send):
            await self.entry.mega_command(
                None, self.message("/mega https://mega.nz/folder/AbC#Key")
            )

        self.assertEqual(len(self.rec.files), 0)
        self.assertEqual(len(self.rec.edited), 1)
        self.assertIn("Failed to send TXT file", self.rec.edited[0]["text"])
        self.assertIn("Telegram upload rejected", self.rec.edited[0]["text"])
        self.assertEqual(len(self.rec.deleted), 0)

    async def test_command_without_args_and_invalid_link(self):
        await self.entry.mega_command(None, self.message("/mega"))
        self.assertIn("Usage:", self.rec.sent[-1]["text"])

        await self.entry.mega_command(
            None, self.message("/mega https://example.com/notmega")
        )
        self.assertIn("No valid MEGA link found", self.rec.sent[-1]["text"])
        self.assertEqual(len(self.rec.files), 0)
        self.assertEqual(len(self.rec.edited), 0)

    async def test_command_reads_link_from_replied_message(self):
        async def fake_scrape(links, settings):
            return 1, [{"name": "a.mp4", "download_url": "https://api/a"}], []

        message = self.message("/mega")
        message.reply_to_message = SimpleNamespace(
            text="https://mega.nz/folder/AbC#Key"
        )
        with mock.patch.object(self.entry, "_scrape_links", fake_scrape):
            await self.entry.mega_command(None, message)
        self.assertEqual(len(self.rec.files), 1)
        self.assertEqual(self.rec.files[0]["content"], "https://api/a\n")

    async def test_scrape_links_collects_results_and_failures_per_link(self):
        class FakeTimeout:
            def __init__(self, total=None):
                self.total = total

        class FakeSessionCM:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, exc_type, exc, tb):
                return False

        fake_aiohttp = SimpleNamespace(
            ClientTimeout=FakeTimeout,
            ClientSession=lambda timeout=None: FakeSessionCM(),
        )
        seen = []

        async def fake_scrape_link(session, api_base, link, attempts=3):
            seen.append((api_base, link, attempts))
            if link.endswith("Bad#Key"):
                raise MODS.links.MegaApiError("HTTP 500: worker error")
            return "Folder", [
                {"name": "a.mp4", "download_url": "https://api/a"}
            ]

        with mock.patch.dict(
            sys.modules, {"aiohttp": fake_aiohttp}
        ), mock.patch.object(self.entry, "scrape_link", fake_scrape_link):
            scraped, collected, failed = await self.entry._scrape_links(
                [
                    "https://mega.nz/folder/Good#Key",
                    "https://mega.nz/folder/Bad#Key",
                ],
                {"api_base": "https://api.test", "api_attempts": 4},
            )
        self.assertEqual(scraped, 1)
        self.assertEqual([f["name"] for f in collected], ["a.mp4"])
        self.assertEqual(
            failed,
            [("https://mega.nz/folder/Bad#Key", "HTTP 500: worker error")],
        )
        self.assertEqual(
            seen,
            [
                ("https://api.test", "https://mega.nz/folder/Good#Key", 4),
                ("https://api.test", "https://mega.nz/folder/Bad#Key", 4),
            ],
        )


class ManifestTests(unittest.TestCase):
    def test_manifest_only_exposes_mega_command_and_api_config(self):
        text = (PLUGIN_DIR / "wzml_plugin.yml").read_text(encoding="utf-8")
        self.assertIn("handler: mega_command", text)
        self.assertIn("TXT file", text)
        self.assertIn("api_base:", text)
        self.assertIn("api_attempts:", text)
        self.assertNotIn("megaqueue", text)
        self.assertNotIn("callbacks:", text)
        self.assertFalse((PLUGIN_DIR / "worker.py").exists())
        self.assertFalse((PLUGIN_DIR / "store.py").exists())
        self.assertFalse((PLUGIN_DIR / "leech_bridge.py").exists())


if __name__ == "__main__":
    unittest.main()
