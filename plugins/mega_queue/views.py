from html import escape

from .links import human_size

CALLBACK_PREFIX = "megaq"
PAGE_SIZE = 8

_VIEW_TITLES = {
    "queue": "📋 Queue",
    "completed": "✅ Completed",
    "failed": "❌ Failed",
}
_STATUS_ICONS = {
    "queued": "⏳",
    "active": "🔄",
    "completed": "✅",
    "failed": "❌",
}


def _callback(user_id, *parts):
    data = ":".join([CALLBACK_PREFIX, str(int(user_id)), *[str(p) for p in parts]])
    if len(data.encode("utf-8")) > 64:
        raise ValueError("MEGA queue callback data exceeds 64 bytes")
    return data


def parse_callback(data):
    parts = str(data or "").split(":")
    if len(parts) < 3 or parts[0] != CALLBACK_PREFIX:
        return None
    try:
        user_id = int(parts[1])
    except (TypeError, ValueError):
        return None
    return user_id, parts[2], parts[3:]


def _source_label(link):
    text = str(link or "")
    if len(text) > 52:
        text = f"{text[:28]}...{text[-18:]}"
    return escape(text, quote=False)


def render_menu(user_id, view, page, counts, items, total, per_page=PAGE_SIZE):
    user_id = int(user_id)
    view = view if view in _VIEW_TITLES else "queue"
    page = max(0, int(page or 0))
    per_page = max(1, int(per_page or PAGE_SIZE))
    total = max(0, int(total or 0))
    max_page = max(0, (total - 1) // per_page) if total else 0
    page = min(page, max_page)
    counts = counts or {}
    queued = int(counts.get("queued", 0) or 0)
    active = int(counts.get("active", 0) or 0)
    completed = int(counts.get("completed", 0) or 0)
    failed = int(counts.get("failed", 0) or 0)

    lines = [
        "<b>☁ MEGA Queue Manager</b>",
        f"┟ <b>Queued</b> → <code>{queued}</code>",
        f"┠ <b>Active</b> → <code>{active}</code>",
        f"┠ <b>Completed</b> → <code>{completed}</code>",
        f"┖ <b>Failed</b> → <code>{failed}</code>",
        "",
        f"<b>{_VIEW_TITLES[view]}</b> • Page <code>{page + 1}/{max_page + 1}</code>"
        f" • Total <code>{total}</code>",
    ]
    if not items:
        lines.append("<i>No items in this view.</i>")
    for offset, item in enumerate(items):
        index = page * per_page + offset + 1
        status = str(item.get("status") or "queued")
        icon = _STATUS_ICONS.get(status, "•")
        kind = item.get("kind") or "file"
        error = str(item.get("error") or "").strip()
        if kind == "source":
            source_link = str(item.get("source_link") or "")
            display = _source_label(source_link)
            href = escape(source_link, quote=True)
            line = f"{index}. {icon} <a href=\"{href}\">{display}</a>"
            if status == "active":
                line += " — scraping..."
            elif status == "queued":
                line += " — queued"
            elif status == "failed":
                line += " — failed"
                if error:
                    line += f"\n   <i>{escape(error[:110], quote=False)}</i>"
            lines.append(line)
            continue

        name = escape(str(item.get("name") or "file"), quote=False)
        size = human_size(item.get("size_bytes") or 0)
        line = f"{index}. {icon} <code>{name}</code> — <code>{size}</code>"
        if status == "active":
            attempts = int(item.get("attempts") or 0)
            line += f" — active{f' (attempt {attempts})' if attempts else ''}"
        elif status == "queued":
            line += " — queued"
        elif status == "completed":
            line += " — uploaded"
        elif status == "failed":
            line += " — failed"
            if error:
                line += f"\n   <i>{escape(error[:110], quote=False)}</i>"
        lines.append(line)

    rows = [
        [
            (f"📋 Queue ({queued + active})", _callback(user_id, "view", "queue", 0)),
            (f"✅ Completed ({completed})", _callback(user_id, "view", "completed", 0)),
            (f"❌ Failed ({failed})", _callback(user_id, "view", "failed", 0)),
        ]
    ]
    if failed > 0:
        rows.append(
            [(f"🔄 Retry All Failed ({failed})", _callback(user_id, "retryall"))]
        )

    if view == "failed" and items:
        retry_buttons = []
        for offset, item in enumerate(items):
            key = str(item.get("key") or "").strip()
            if not key or item.get("status") != "failed":
                continue
            index = page * per_page + offset + 1
            if item.get("kind") == "source":
                label = f"🔄 Retry Link #{index}"
            else:
                raw_name = str(item.get("name") or "file")
                short = raw_name if len(raw_name) <= 16 else f"{raw_name[:15]}…"
                label = f"🔄 Retry {short}"
            retry_buttons.append((label, _callback(user_id, "retry", key)))
        for i in range(0, len(retry_buttons), 2):
            rows.append(retry_buttons[i : i + 2])

    if max_page > 0:
        nav = []
        if page > 0:
            nav.append(("◀ Prev", _callback(user_id, "view", view, page - 1)))
        if page < max_page:
            nav.append(("Next ▶", _callback(user_id, "view", view, page + 1)))
        if nav:
            rows.append(nav)
    rows.append(
        [
            ("🔄 Refresh", _callback(user_id, "view", view, page)),
            ("✖ Close", _callback(user_id, "close")),
        ]
    )
    return "\n".join(lines), rows
