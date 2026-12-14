import time

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from .links import file_key, source_key


class MegaQueueStore:
    def __init__(self, collection, clock=time.time):
        self.col = collection
        self.clock = clock

    async def ensure_indexes(self):
        await self.col.create_index(
            [("user_id", 1), ("status", 1), ("queued_at", 1), ("order", 1)]
        )
        await self.col.create_index(
            [("user_id", 1), ("status", 1), ("completed_at", -1)]
        )
        await self.col.create_index(
            [("user_id", 1), ("status", 1), ("updated_at", -1)]
        )

    async def enqueue_files(
        self,
        user_id,
        chat_id,
        files,
        source_link="",
        folder_name="",
    ):
        user_id = int(user_id)
        chat_id = int(chat_id or user_id)
        now = float(self.clock())
        added = 0
        skipped = 0
        for order, raw in enumerate(files or ()):
            name = str(
                raw.get("name")
                or raw.get("file_name")
                or raw.get("filename")
                or ""
            ).strip()
            if not name:
                skipped += 1
                continue
            size_bytes = max(
                0,
                int(raw.get("size_bytes") or raw.get("size") or raw.get("bytes") or 0),
            )
            download_url = str(
                raw.get("download_url")
                or raw.get("download")
                or raw.get("url")
                or ""
            ).strip()
            key = file_key(name, size_bytes)
            doc_id = f"{user_id}:file:{key}"
            queued_at = now + (order * 0.000001)
            doc = {
                "_id": doc_id,
                "user_id": user_id,
                "chat_id": chat_id,
                "key": key,
                "kind": "file",
                "name": name,
                "size_bytes": size_bytes,
                "download_url": download_url,
                "source_link": source_link,
                "folder_name": str(folder_name or ""),
                "status": "queued",
                "attempts": 0,
                "error": "",
                "created_at": queued_at,
                "queued_at": queued_at,
                "updated_at": queued_at,
                "order": order,
            }
            try:
                result = await self.col.update_one(
                    {"_id": doc_id},
                    {"$setOnInsert": doc},
                    upsert=True,
                )
            except DuplicateKeyError:
                skipped += 1
                continue
            if getattr(result, "upserted_id", None) is not None:
                added += 1
            else:
                skipped += 1
        return added, skipped

    async def enqueue_source_failure(self, user_id, chat_id, source_link, error):
        user_id = int(user_id)
        chat_id = int(chat_id or user_id)
        now = float(self.clock())
        key = source_key(source_link)
        doc_id = f"{user_id}:source:{key}"
        doc = {
            "_id": doc_id,
            "user_id": user_id,
            "chat_id": chat_id,
            "key": key,
            "kind": "source",
            "name": "Source link",
            "size_bytes": 0,
            "download_url": "",
            "source_link": source_link,
            "folder_name": "",
            "status": "failed",
            "attempts": 1,
            "error": str(error or "Failed to scrape MEGA link")[:500],
            "created_at": now,
            "queued_at": now,
            "updated_at": now,
            "order": 0,
        }
        try:
            result = await self.col.update_one(
                {"_id": doc_id},
                {"$setOnInsert": doc},
                upsert=True,
            )
        except DuplicateKeyError:
            return False
        return getattr(result, "upserted_id", None) is not None

    async def delete_item(self, item_id):
        await self.col.delete_one({"_id": item_id})

    async def reset_active(self):
        now = float(self.clock())
        result = await self.col.update_many(
            {"status": "active"},
            {
                "$set": {"status": "queued", "updated_at": now},
                "$unset": {"started_at": ""},
            },
        )
        return int(getattr(result, "modified_count", 0) or 0)

    async def claim_next(self):
        now = float(self.clock())
        return await self.col.find_one_and_update(
            {"status": "queued"},
            {
                "$set": {"status": "active", "started_at": now, "updated_at": now},
                "$inc": {"attempts": 1},
            },
            sort=[("queued_at", 1), ("order", 1), ("_id", 1)],
            return_document=ReturnDocument.AFTER,
        )

    async def requeue(self, item_id):
        now = float(self.clock())
        await self.col.update_one(
            {"_id": item_id},
            {
                "$set": {"status": "queued", "updated_at": now},
                "$unset": {"started_at": ""},
            },
        )

    async def mark_completed(self, item_id, upload_chat_id=None, message_id=None):
        now = float(self.clock())
        update = {
            "$set": {
                "status": "completed",
                "completed_at": now,
                "updated_at": now,
            },
            "$unset": {"error": "", "started_at": ""},
        }
        if upload_chat_id is not None:
            update["$set"]["upload_chat_id"] = int(upload_chat_id)
        if message_id is not None:
            update["$set"]["message_id"] = int(message_id)
        await self.col.update_one({"_id": item_id}, update)

    async def mark_failed(self, item_id, error):
        now = float(self.clock())
        await self.col.update_one(
            {"_id": item_id},
            {
                "$set": {
                    "status": "failed",
                    "error": str(error or "Unknown error")[:500],
                    "updated_at": now,
                },
                "$unset": {"started_at": ""},
            },
        )

    async def retry_failed(self, user_id, key=None):
        user_id = int(user_id)
        query = {"user_id": user_id, "status": "failed"}
        if key:
            query["key"] = str(key)
        now = float(self.clock())
        result = await self.col.update_many(
            query,
            {
                "$set": {
                    "status": "queued",
                    "queued_at": now,
                    "updated_at": now,
                    "error": "",
                },
                "$unset": {"started_at": ""},
            },
        )
        return int(getattr(result, "modified_count", 0) or 0)

    async def get_counts(self, user_id):
        user_id = int(user_id)
        base = {"user_id": user_id}
        counts = {}
        for status in ("queued", "active", "completed", "failed"):
            counts[status] = int(
                await self.col.count_documents({**base, "status": status})
            )
        counts["total"] = sum(counts.values())
        return counts

    async def list_items(self, user_id, view, page=0, per_page=8):
        user_id = int(user_id)
        page = max(0, int(page or 0))
        per_page = max(1, int(per_page or 8))
        if view == "completed":
            query = {"user_id": user_id, "status": "completed"}
            sort = [("completed_at", -1), ("_id", 1)]
        elif view == "failed":
            query = {"user_id": user_id, "status": "failed"}
            sort = [("updated_at", -1), ("_id", 1)]
        else:
            view = "queue"
            query = {"user_id": user_id, "status": {"$in": ["queued", "active"]}}
            sort = [("queued_at", 1), ("order", 1), ("_id", 1)]
        total = int(await self.col.count_documents(query))
        max_page = max(0, (total - 1) // per_page) if total else 0
        page = min(page, max_page)
        skip = page * per_page
        cursor = self.col.find(query).sort(sort).skip(skip).limit(per_page)
        items = [doc async for doc in cursor]
        return items, total, page
