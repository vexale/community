"""Flask WSGI adapter for the aiogram 3 community bot.

Each WSGI request gets its own asyncio loop, Bot, Dispatcher, and aiohttp
session. FSM state and processed update IDs are persisted in SQLite.
"""

import asyncio
import copy
import hmac
import logging
import os
from pathlib import Path
from typing import Any, Awaitable, Callable

from dotenv import load_dotenv
import aiohttp

# Read local secrets before importing config.py (which reads BOT_TOKEN).
load_dotenv(Path(__file__).with_name(".env"), override=False)

from aiogram import Bot, Dispatcher, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError, TelegramServerError
from aiogram.enums import ParseMode
from aiogram.fsm.storage.base import BaseStorage, StorageKey
from aiogram.types import BotCommand, MenuButtonCommands, Update
from flask import Flask, abort, jsonify, request

from admin_handlers import router as admin_router
from config import BOT_TOKEN, PROXY_URL
from database import init_db, seed_settings
from handlers import router
from bridge_handlers import router as bridge_router
from config import DISCORD_PUBLIC_KEY
from discord_bridge import handle_interaction, verify_request
from texts import TEXTS

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

WEBHOOK_URL = os.getenv(
    "WEBHOOK_URL", "https://vexale.pythonanywhere.com/webhook"
).strip()
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "").strip()
SET_WEBHOOK_SECRET = os.getenv("SET_WEBHOOK_SECRET", "").strip()

_is_initialized = False
_project_dir = Path(__file__).resolve().parent
_fsm_db = _project_dir / "fsm_storage.sqlite3"


class RetryingAiohttpSession(AiohttpSession):
    """Retry transient Telegram API and proxy failures with a fresh session."""

    @staticmethod
    def _is_retryable_telegram_error(exc: Exception) -> bool:
        if isinstance(exc, (TelegramServerError, TelegramNetworkError, aiohttp.ClientError, asyncio.TimeoutError, OSError)):
            return True
        details = f"{type(exc).__name__}: {exc}".lower()
        return any(marker in details for marker in ("proxy", "502", "503", "504", "timeout", "temporarily", "reset", "closed"))

    async def make_request(self, bot, method, timeout=None):
        effective_timeout = timeout or 8
        for attempt in range(6):
            try:
                return await super().make_request(bot, method, timeout=effective_timeout)
            except Exception as exc:
                if not self._is_retryable_telegram_error(exc) or attempt == 5:
                    raise
                await self.close()
                await asyncio.sleep(0.25 * (attempt + 1))


class SQLiteFSMStorage(BaseStorage):
    """Small loop-independent aiogram storage for PythonAnywhere WSGI requests."""

    def __init__(self, path: Path) -> None:
        self.path = path

    async def _ensure_table(self) -> None:
        import aiosqlite
        async with aiosqlite.connect(str(self.path), timeout=30) as db:
            await db.execute("CREATE TABLE IF NOT EXISTS fsm (storage_key TEXT PRIMARY KEY, state TEXT, data TEXT NOT NULL DEFAULT '{}')")
            await db.commit()

    @staticmethod
    def _key(key: StorageKey) -> str:
        return ":".join(str(getattr(key, part)) for part in ("bot_id", "chat_id", "user_id", "thread_id", "business_connection_id", "destiny"))

    async def get_state(self, key: StorageKey) -> str | None:
        import aiosqlite
        await self._ensure_table()
        async with aiosqlite.connect(str(self.path), timeout=30) as db:
            async with db.execute("SELECT state FROM fsm WHERE storage_key=?", (self._key(key),)) as cur:
                row = await cur.fetchone()
        return row[0] if row else None

    async def set_state(self, key: StorageKey, state: Any = None) -> None:
        import aiosqlite
        from aiogram.fsm.state import State
        await self._ensure_table()
        value = state.state if isinstance(state, State) else state
        async with aiosqlite.connect(str(self.path), timeout=30) as db:
            await db.execute("INSERT INTO fsm(storage_key,state,data) VALUES(?,?, '{}') ON CONFLICT(storage_key) DO UPDATE SET state=excluded.state", (self._key(key), value))
            await db.commit()

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        import aiosqlite, json
        await self._ensure_table()
        async with aiosqlite.connect(str(self.path), timeout=30) as db:
            async with db.execute("SELECT data FROM fsm WHERE storage_key=?", (self._key(key),)) as cur:
                row = await cur.fetchone()
        return json.loads(row[0]) if row else {}

    async def set_data(self, key: StorageKey, data: dict[str, Any]) -> None:
        import aiosqlite, json
        await self._ensure_table()
        async with aiosqlite.connect(str(self.path), timeout=30) as db:
            await db.execute("INSERT INTO fsm(storage_key,state,data) VALUES(?,NULL,?) ON CONFLICT(storage_key) DO UPDATE SET data=excluded.data", (self._key(key), json.dumps(data, ensure_ascii=False)))
            await db.commit()

    async def close(self) -> None:
        return None


_fsm_storage = SQLiteFSMStorage(_fsm_db)


async def _ensure_initialized() -> None:
    """Initialize the schema and default rows once per WSGI process."""
    global _is_initialized
    if _is_initialized:
        return
    if not BOT_TOKEN or BOT_TOKEN == "your_bot_token_here":
        raise RuntimeError("Set BOT_TOKEN in the local .env or PythonAnywhere environment.")

    await init_db()
    await seed_settings({
        "welcome_ar": TEXTS["ar"]["welcome"],
        "welcome_en": TEXTS["en"]["welcome"],
    })
    _is_initialized = True


def _copy_router(source: Router) -> Router:
    """Make a fresh router tree so it can be attached to each new Dispatcher."""
    return copy.deepcopy(source)


async def _with_bot(
    operation: Callable[..., Awaitable[Any]], *args: Any
) -> Any:
    """Run a bot operation with resources bound to this asyncio event loop."""
    await _ensure_initialized()
    session = RetryingAiohttpSession(proxy=PROXY_URL or None)
    try:
        bot = Bot(
            BOT_TOKEN,
            session=session,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        dp = Dispatcher(storage=_fsm_storage)
        dp.include_router(_copy_router(bridge_router))
        dp.include_router(_copy_router(router))
        dp.include_router(_copy_router(admin_router))
        return await operation(bot, dp, *args)
    finally:
        await session.close()


async def _feed_update(bot: Bot, dp: Dispatcher, payload: dict[str, Any]) -> None:
    update = Update.model_validate(payload, context={"bot": bot})
    await dp.feed_update(bot, update)


async def _register_webhook(bot: Bot, _dp: Dispatcher) -> bool:
    await bot.set_my_commands([
        BotCommand(command="start", description="Start / الرئيسية"),
        BotCommand(command="language", description="Change language / تغيير اللغة"),
        BotCommand(command="maintenance", description="Owner: toggle maintenance"),
        BotCommand(command="summary", description="Owner: last 30-day summary"),
        BotCommand(command="idstats", description="Owner: Plato ID statistics"),
    ])
    await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    return await bot.set_webhook(
        url=WEBHOOK_URL,
        drop_pending_updates=True,
        secret_token=WEBHOOK_SECRET or None,
    )


app = Flask(__name__)
application = app


@app.get("/")
def health_check():
    return "OK", 200


@app.post("/webhook")
def telegram_webhook():
    if WEBHOOK_SECRET:
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(supplied, WEBHOOK_SECRET):
            abort(403)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Expected a JSON Telegram Update"), 400
    update_id = payload.get("update_id")
    if not isinstance(update_id, int):
        return jsonify(error="Missing or invalid update_id"), 400
    try:
        import aiosqlite
        async def _claim_update() -> bool:
            async with aiosqlite.connect(str(_fsm_db), timeout=30) as db:
                await db.execute("CREATE TABLE IF NOT EXISTS processed_updates (update_id INTEGER PRIMARY KEY, processed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                try:
                    await db.execute("INSERT INTO processed_updates(update_id) VALUES (?)", (update_id,))
                except aiosqlite.IntegrityError:
                    return False
                await db.execute("DELETE FROM processed_updates WHERE update_id < ?", (update_id - 10000,))
                await db.commit()
                return True
        if not asyncio.run(_claim_update()):
            return "OK", 200
        asyncio.run(_with_bot(_feed_update, payload))
    except Exception:
        logger.exception("Failed to process Telegram update")
        return "OK", 200
    return "OK", 200


@app.post("/discord")
def discord_interactions():
    signature = request.headers.get("X-Signature-Ed25519", "")
    timestamp = request.headers.get("X-Signature-Timestamp", "")
    if not DISCORD_PUBLIC_KEY or not verify_request(DISCORD_PUBLIC_KEY, timestamp, signature, request.get_data()):
        return jsonify(error="Invalid signature"), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="Invalid JSON"), 400
    try:
        response = handle_interaction(payload)
        return jsonify(response), 200
    except Exception:
        logger.exception("Discord interaction failed")
        return jsonify(error="Interaction failed"), 500


@app.post("/set_webhook")
def set_webhook():
    if not SET_WEBHOOK_SECRET:
        return jsonify(error="SET_WEBHOOK_SECRET is not configured"), 503
    supplied = request.headers.get("X-Setup-Secret", "")
    if not hmac.compare_digest(supplied, SET_WEBHOOK_SECRET):
        abort(403)
    if not WEBHOOK_URL.startswith("https://"):
        return jsonify(error="WEBHOOK_URL must use HTTPS"), 500

    try:
        asyncio.run(_with_bot(_register_webhook))
    except Exception:
        logger.exception("Telegram setWebhook failed")
        return jsonify(error="Telegram rejected setWebhook"), 502
    return jsonify(status="ok", webhook_url=WEBHOOK_URL, pending_updates_dropped=True)
