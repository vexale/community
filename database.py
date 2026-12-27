"""SQLite persistence helpers for users and forwarded support tickets."""

from pathlib import Path

import aiosqlite

DB_PATH = Path(__file__).with_name("community_bot.sqlite3")


async def init_db(db_path: str | Path = DB_PATH) -> None:
    """Create the database tables if they do not already exist."""
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute("PRAGMA foreign_keys = ON")
        async with db.execute("PRAGMA table_info(tickets)") as cursor:
            legacy_columns = {row[1] async for row in cursor}
        if legacy_columns and "forwarded_msg_id" in legacy_columns:
            await db.execute("ALTER TABLE tickets RENAME TO telegram_reply_tickets")
        await db.execute("""CREATE TABLE IF NOT EXISTS tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT, tg_user_id INTEGER NOT NULL,
            tg_username TEXT, plato_id TEXT NOT NULL, category TEXT NOT NULL,
            original_text TEXT, translated_text TEXT, discord_channel_id INTEGER,
            discord_message_id INTEGER, status TEXT NOT NULL DEFAULT 'Open',
            admin_note TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            activity_log TEXT NOT NULL DEFAULT '[]')""")
        async with db.execute("PRAGMA table_info(tickets)") as cursor:
            ticket_columns = {row[1] async for row in cursor}
        if "activity_log" not in ticket_columns:
            await db.execute("ALTER TABLE tickets ADD COLUMN activity_log TEXT NOT NULL DEFAULT '[]'")
        await db.execute("INSERT OR IGNORE INTO sqlite_sequence(name,seq) VALUES('tickets',100)")
        await db.execute("""CREATE TABLE IF NOT EXISTS telegram_reply_tickets (
            forwarded_msg_id INTEGER NOT NULL, chat_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL, ticket_type TEXT NOT NULL,
            PRIMARY KEY (forwarded_msg_id, chat_id))""")
        await db.execute(
            """CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                language TEXT NOT NULL DEFAULT 'en'
            )"""
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            )"""
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT,
                url TEXT,
                position INTEGER DEFAULT 0,
                sort_order INTEGER NOT NULL DEFAULT 0
            )"""
        )
        async with db.execute("PRAGMA table_info(channels)") as cursor:
            channel_columns = {row[1] async for row in cursor}
        if "sort_order" not in channel_columns:
            await db.execute("ALTER TABLE channels ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
            await db.execute("UPDATE channels SET sort_order = COALESCE(position, 0)")
        await db.execute(
            "DELETE FROM channels WHERE LOWER(TRIM(title)) IN (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "folder_link", "new_updates_link", "rules_guide_link", "polls_link",
                "مجلد المجتمع", "آخر التحديثات", "القواعد والإرشادات", "استطلاعات الرأي",
            ),
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS custom_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                mode TEXT NOT NULL CHECK(mode IN ('direct', 'branches')),
                direct_url TEXT,
                sort_order INTEGER NOT NULL DEFAULT 0
            )"""
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS custom_branches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL REFERENCES custom_items(id) ON DELETE CASCADE,
                title TEXT NOT NULL,
                url TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0
            )"""
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS telegram_album_items (
                album_key TEXT NOT NULL,
                chat_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL,
                plato_id TEXT NOT NULL,
                language TEXT NOT NULL DEFAULT 'en',
                caption TEXT NOT NULL DEFAULT '',
                file_id TEXT NOT NULL,
                filename TEXT NOT NULL,
                media_type TEXT NOT NULL CHECK(media_type IN ('photo', 'video')),
                created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
                claimed_at TEXT,
                PRIMARY KEY (chat_id, message_id)
            )"""
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_telegram_album_items_key ON telegram_album_items(album_key, created_at)"
        )
        await db.commit()


async def seed_channels(defaults: list[tuple[str, str]], db_path: str | Path = DB_PATH) -> None:
    """Seed configured links only when no channel rows exist."""
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute("SELECT COUNT(*) FROM channels") as cursor:
            row = await cursor.fetchone()
        if row and row[0] == 0:
            await db.executemany(
                "INSERT INTO channels (title, url, position, sort_order) VALUES (?, ?, ?, ?)",
                [(title, url, index, index) for index, (title, url) in enumerate(defaults) if url],
            )
            await db.commit()


async def seed_settings(defaults: dict[str, str], db_path: str | Path = DB_PATH) -> None:
    """Insert default settings without overwriting admin-edited values."""
    async with aiosqlite.connect(str(db_path)) as db:
        await db.executemany(
            "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
            list(defaults.items()),
        )
        await db.commit()


async def register_user(user_id: int, language: str = "en", db_path: str | Path = DB_PATH) -> None:
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            "INSERT INTO users (user_id, language) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO NOTHING", (user_id, language)
        )
        await db.commit()


async def get_users(db_path: str | Path = DB_PATH) -> list[int]:
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute("SELECT user_id FROM users ORDER BY user_id") as cursor:
            return [row[0] async for row in cursor]


async def get_setting(key: str, default: str = "", db_path: str | Path = DB_PATH) -> str:
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute("SELECT value FROM settings WHERE key = ?", (key,)) as cursor:
            row = await cursor.fetchone()
    return row[0] if row else default


async def set_setting(key: str, value: str, db_path: str | Path = DB_PATH) -> None:
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value)
        )
        await db.commit()


async def list_channels(db_path: str | Path = DB_PATH) -> list[tuple[int, str, str, int]]:
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute(
            "SELECT id, title, url, sort_order FROM channels ORDER BY sort_order, id"
        ) as cursor:
            return [row async for row in cursor]


async def add_channel(title: str, url: str, db_path: str | Path = DB_PATH) -> None:
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            "INSERT INTO channels (title, url, position, sort_order) VALUES (?, ?, "
            "(SELECT COALESCE(MAX(sort_order), -1) + 1 FROM channels), "
            "(SELECT COALESCE(MAX(sort_order), -1) + 1 FROM channels))", (title, url)
        )
        await db.commit()


async def update_channel(channel_id: int, field: str, value: str, db_path: str | Path = DB_PATH) -> None:
    if field not in {"title", "url"}:
        raise ValueError("field must be title or url")
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(f"UPDATE channels SET {field} = ? WHERE id = ?", (value, channel_id))
        await db.commit()


async def delete_channel(channel_id: int, db_path: str | Path = DB_PATH) -> None:
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute("DELETE FROM channels WHERE id = ?", (channel_id,))
        await db.commit()


async def list_custom_items(db_path: str | Path = DB_PATH):
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute("SELECT id, title, mode, direct_url, sort_order FROM custom_items ORDER BY sort_order, id") as cursor:
            return [row async for row in cursor]


async def get_custom_item(item_id: int, db_path: str | Path = DB_PATH):
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute("SELECT id, title, mode, direct_url, sort_order FROM custom_items WHERE id = ?", (item_id,)) as cursor:
            return await cursor.fetchone()


async def add_custom_item(title: str, mode: str, direct_url: str | None = None, db_path: str | Path = DB_PATH) -> int:
    if mode not in {"direct", "branches"}:
        raise ValueError("mode must be direct or branches")
    async with aiosqlite.connect(str(db_path)) as db:
        cursor = await db.execute("INSERT INTO custom_items(title, mode, direct_url, sort_order) VALUES (?, ?, ?, (SELECT COALESCE(MAX(sort_order), -1) + 1 FROM custom_items))", (title, mode, direct_url))
        await db.commit()
        return cursor.lastrowid


async def update_custom_item(item_id: int, field: str, value: str | None, db_path: str | Path = DB_PATH) -> None:
    if field not in {"title", "direct_url"}:
        raise ValueError("unsupported custom item field")
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(f"UPDATE custom_items SET {field} = ? WHERE id = ?", (value, item_id))
        await db.commit()


async def delete_custom_item(item_id: int, db_path: str | Path = DB_PATH) -> None:
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("DELETE FROM custom_items WHERE id = ?", (item_id,))
        await db.commit()


async def list_custom_branches(item_id: int, db_path: str | Path = DB_PATH):
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute("SELECT id, item_id, title, url, sort_order FROM custom_branches WHERE item_id = ? ORDER BY sort_order, id", (item_id,)) as cursor:
            return [row async for row in cursor]


async def add_custom_branch(item_id: int, title: str, url: str, db_path: str | Path = DB_PATH) -> None:
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute("INSERT INTO custom_branches(item_id, title, url, sort_order) VALUES (?, ?, ?, (SELECT COALESCE(MAX(sort_order), -1) + 1 FROM custom_branches WHERE item_id = ?))", (item_id, title, url, item_id))
        await db.commit()


async def update_custom_branch(branch_id: int, field: str, value: str, db_path: str | Path = DB_PATH) -> None:
    if field not in {"title", "url"}:
        raise ValueError("unsupported branch field")
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(f"UPDATE custom_branches SET {field} = ? WHERE id = ?", (value, branch_id))
        await db.commit()


async def delete_custom_branch(branch_id: int, db_path: str | Path = DB_PATH) -> None:
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute("DELETE FROM custom_branches WHERE id = ?", (branch_id,))
        await db.commit()


async def move_order(table: str, row_id: int, direction: str, parent_id: int | None = None, db_path: str | Path = DB_PATH) -> bool:
    specs = {"channels": ("channels", None), "items": ("custom_items", None), "branches": ("custom_branches", "item_id")}
    if table not in specs or direction not in {"up", "down"}:
        raise ValueError("invalid reorder request")
    table_name, parent_column = specs[table]
    condition = f"{parent_column} = ?" if parent_column else "1 = 1"
    params = (parent_id,) if parent_column else ()
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute(f"SELECT id, sort_order FROM {table_name} WHERE {condition} ORDER BY sort_order, id", params) as cursor:
            rows = await cursor.fetchall()
        index = next((i for i, row in enumerate(rows) if row[0] == row_id), None)
        neighbor = None if index is None else index + (-1 if direction == "up" else 1)
        if neighbor is None or neighbor < 0 or neighbor >= len(rows):
            return False
        reordered = list(rows)
        reordered[index], reordered[neighbor] = reordered[neighbor], reordered[index]
        await db.execute("BEGIN IMMEDIATE")
        await db.executemany(
            f"UPDATE {table_name} SET sort_order = ? WHERE id = ?",
            [(order, row[0]) for order, row in enumerate(reordered)],
        )
        await db.commit()
        return True


async def get_language(user_id: int, db_path: str | Path = DB_PATH) -> str | None:
    """Return the saved language for a user, or None if the user is not stored."""
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute(
            "SELECT language FROM users WHERE user_id = ?", (user_id,)
        ) as cursor:
            row = await cursor.fetchone()
    return row[0] if row else None


async def set_language(
    user_id: int, language: str, db_path: str | Path = DB_PATH
) -> None:
    """Insert or update a user's language preference."""
    if language not in {"ar", "en"}:
        raise ValueError("language must be 'ar' or 'en'")
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            """INSERT INTO users (user_id, language) VALUES (?, ?)
               ON CONFLICT(user_id) DO UPDATE SET language = excluded.language""",
            (user_id, language),
        )
        await db.commit()


async def save_ticket(
    forwarded_msg_id: int,
    chat_id: int,
    user_id: int,
    ticket_type: str,
    db_path: str | Path = DB_PATH,
) -> None:
    """Map a report-channel post (chat ID + message ID) to its target user."""
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(
            """INSERT OR REPLACE INTO telegram_reply_tickets
               (forwarded_msg_id, chat_id, user_id, ticket_type)
               VALUES (?, ?, ?, ?)""",
            (forwarded_msg_id, chat_id, user_id, ticket_type),
        )
        await db.commit()


async def get_ticket_user(
    forwarded_msg_id: int, chat_id: int, db_path: str | Path = DB_PATH
) -> tuple[int, str] | None:
    """Return (user_id, ticket_type) for a mapped report-channel post."""
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute(
            """SELECT user_id, ticket_type FROM telegram_reply_tickets
               WHERE forwarded_msg_id = ? AND chat_id = ?""",
            (forwarded_msg_id, chat_id),
        ) as cursor:
            row = await cursor.fetchone()
    return (row[0], row[1]) if row else None


async def create_discord_ticket(tg_user_id: int, tg_username: str, plato_id: str, category: str, original_text: str, db_path: str | Path = DB_PATH) -> int:
    async with aiosqlite.connect(str(db_path)) as db:
        cur = await db.execute("INSERT INTO tickets(tg_user_id,tg_username,plato_id,category,original_text) VALUES(?,?,?,?,?)", (tg_user_id, tg_username, plato_id, category, original_text))
        await db.commit()
        return int(cur.lastrowid)


async def get_discord_ticket(ticket_id: int, db_path: str | Path = DB_PATH):
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute("SELECT id,tg_user_id,tg_username,plato_id,category,original_text,translated_text,discord_channel_id,discord_message_id,status,admin_note,created_at,activity_log FROM tickets WHERE id=?", (ticket_id,)) as cur:
            return await cur.fetchone()


async def update_discord_ticket(ticket_id: int, db_path: str | Path = DB_PATH, **fields) -> None:
    allowed = {"translated_text", "discord_channel_id", "discord_message_id", "status", "admin_note", "activity_log"}
    if not fields or not set(fields).issubset(allowed):
        raise ValueError("unsupported ticket fields")
    sql = ",".join(f"{name}=?" for name in fields)
    async with aiosqlite.connect(str(db_path)) as db:
        await db.execute(f"UPDATE tickets SET {sql} WHERE id=?", (*fields.values(), ticket_id))
        await db.commit()


async def submission_wait_seconds(
    user_id: int, cooldown_seconds: int = 180, db_path: str | Path = DB_PATH
) -> int:
    """Return remaining cooldown after the user's most recent ticket, if any."""
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute(
            """SELECT COALESCE(
                       CAST((julianday('now') - julianday(created_at)) * 86400 AS INTEGER),
                       ?
                   )
                   FROM tickets WHERE tg_user_id = ? ORDER BY id DESC LIMIT 1""",
            (cooldown_seconds, user_id),
        ) as cursor:
            row = await cursor.fetchone()
    if not row:
        return 0
    return max(0, cooldown_seconds - max(0, int(row[0])))


async def stage_album_item(
    *,
    album_key: str,
    chat_id: int,
    message_id: int,
    user_id: int,
    username: str,
    category: str,
    plato_id: str,
    language: str,
    caption: str,
    file_id: str,
    filename: str,
    media_type: str,
    db_path: str | Path = DB_PATH,
) -> None:
    """Persist one album item's Telegram file ID; never persist binary media."""
    async with aiosqlite.connect(str(db_path), timeout=30) as db:
        await db.execute(
            """INSERT OR IGNORE INTO telegram_album_items
               (album_key, chat_id, message_id, user_id, username, category,
                plato_id, language, caption, file_id, filename, media_type)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (album_key, chat_id, message_id, user_id, username, category,
             plato_id, language, caption, file_id, filename, media_type),
        )
        await db.commit()


async def claim_album_items(
    album_key: str,
    db_path: str | Path = DB_PATH,
    settle_seconds: int = 1,
) -> list[tuple]:
    """Atomically claim a settled album, returning rows in Telegram order."""
    async with aiosqlite.connect(str(db_path), timeout=30) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            "DELETE FROM telegram_album_items WHERE created_at < datetime('now', '-1 hour')"
        )
        async with db.execute(
            """SELECT album_key, chat_id, message_id, user_id, username, category,
                      plato_id, language, caption, file_id, filename, media_type,
                      created_at, claimed_at
               FROM telegram_album_items
               WHERE album_key = ?
                 AND (claimed_at IS NULL OR claimed_at < datetime('now', '-10 minutes'))
               ORDER BY message_id""",
            (album_key,),
        ) as cursor:
            rows = await cursor.fetchall()
        if not rows or await _album_is_still_arriving(db, album_key, settle_seconds):
            await db.commit()
            return []
        await db.execute(
            """UPDATE telegram_album_items
               SET claimed_at = CURRENT_TIMESTAMP
               WHERE album_key = ?
                 AND (claimed_at IS NULL OR claimed_at < datetime('now', '-10 minutes'))""",
            (album_key,),
        )
        await db.commit()
        return rows


async def _album_is_still_arriving(db, album_key: str, settle_seconds: int) -> bool:
    async with db.execute(
        """SELECT 1 FROM telegram_album_items
           WHERE album_key = ?
             AND julianday(created_at) >= julianday('now') - (? / 86400.0)
           LIMIT 1""",
        (album_key, max(0, int(settle_seconds))),
    ) as cursor:
        return await cursor.fetchone() is not None


async def delete_album_items(album_key: str, db_path: str | Path = DB_PATH) -> None:
    async with aiosqlite.connect(str(db_path), timeout=30) as db:
        await db.execute("DELETE FROM telegram_album_items WHERE album_key = ?", (album_key,))
        await db.commit()


async def release_album_items(album_key: str, db_path: str | Path = DB_PATH) -> None:
    """Make a failed dispatch retryable without duplicating a successful claim."""
    async with aiosqlite.connect(str(db_path), timeout=30) as db:
        await db.execute("UPDATE telegram_album_items SET claimed_at = NULL WHERE album_key = ?", (album_key,))
        await db.commit()


async def get_ticket_summary(days: int = 30, db_path: str | Path = DB_PATH) -> dict[str, int]:
    """Return distinct users and category counts for the requested recent period."""
    async with aiosqlite.connect(str(db_path)) as db:
        async with db.execute(
            """SELECT COUNT(DISTINCT tg_user_id),
                      SUM(CASE WHEN category = 'general' THEN 1 ELSE 0 END),
                      SUM(CASE WHEN category = 'bug' THEN 1 ELSE 0 END),
                      SUM(CASE WHEN category = 'suggestion' THEN 1 ELSE 0 END)
               FROM tickets
               WHERE created_at >= datetime('now', ?)""",
            (f"-{int(days)} days",),
        ) as cursor:
            row = await cursor.fetchone()
    return {
        "users": int(row[0] or 0),
        "general": int(row[1] or 0),
        "bug": int(row[2] or 0),
        "suggestion": int(row[3] or 0),
    }


async def get_plato_id_stats(
    days: int | None = 30, db_path: str | Path = DB_PATH
) -> list[dict[str, int | str]]:
    """Aggregate ticket counts by trimmed, case-insensitive Plato ID."""
    async with aiosqlite.connect(str(db_path)) as db:
        query = "SELECT plato_id, category FROM tickets"
        params: tuple[str, ...] = ()
        if days is not None:
            query += " WHERE created_at >= datetime('now', ?)"
            params = (f"-{int(days)} days",)
        query += " ORDER BY id"
        async with db.execute(query, params) as cursor:
            rows = await cursor.fetchall()

    grouped: dict[str, dict[str, int | str]] = {}
    for raw_plato_id, category in rows:
        display = str(raw_plato_id or "").strip() or "(No Plato ID)"
        normalized = display.casefold() if display != "(No Plato ID)" else ""
        entry = grouped.setdefault(
            normalized,
            {"plato_id": display, "general": 0, "bug": 0, "suggestion": 0, "total": 0},
        )
        # Rows are ordered by ticket ID, so later input retains the latest spelling.
        entry["plato_id"] = display
        if category in {"general", "bug", "suggestion"}:
            entry[category] = int(entry[category]) + 1
            entry["total"] = int(entry["total"]) + 1

    return sorted(
        grouped.values(),
        key=lambda item: (-int(item["total"]), str(item["plato_id"]).casefold()),
    )
