"""Sequential Discord support bridge; interactions are authenticated and acknowledged first."""
import asyncio
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone

import aiohttp
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

from config import DISCORD_BOT_TOKEN, DISCORD_BUGS_CHANNEL_ID, DISCORD_PUBLIC_KEY, DISCORD_SUGGESTIONS_CHANNEL_ID, PROXY_URL
from database import create_discord_ticket, get_discord_ticket, update_discord_ticket

log = logging.getLogger(__name__)
API = "https://discord.com/api/v10"
_action_lock = threading.Lock()


def proxy_map():
    return {"http": PROXY_URL, "https": PROXY_URL} if PROXY_URL else None


async def discord_request(method, path, *, json_data=None, data=None, headers=None):
    h = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}", "User-Agent": "CommunitySupportBridge/1.0"}
    if headers:
        h.update(headers)
    timeout = aiohttp.ClientTimeout(total=25)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.request(method, API + path, json=json_data, data=data, headers=h, proxy=PROXY_URL or None) as resp:
            body = await resp.text()
            if resp.status >= 300:
                raise RuntimeError(f"Discord API {resp.status}: {body[:300]}")
            return json.loads(body) if body else None


def _embed(ticket):
    tid, tg_user, username, plato, category, original, translated, channel, message, status, note, created = ticket
    fields = [
        {"name": "Ticket", "value": f"#{tid}", "inline": True},
        {"name": "Plato ID", "value": str(plato)[:1024], "inline": True},
        {"name": "Status", "value": status, "inline": True},
        {"name": "Original Text", "value": (original or "(media attached)")[:1024], "inline": False},
        {"name": "English Translation", "value": (translated or "(translation unavailable)")[:1024], "inline": False},
    ]
    if note:
        fields.append({"name": "Admin Note", "value": note[:1024], "inline": False})
    return {"title": f"{'Bug Report' if category == 'bug' else 'Suggestion'} · #{tid}", "color": 0x5865F2, "fields": fields, "timestamp": created}


def _components(ticket_id):
    return [{"type": 1, "components": [
        {"type": 2, "style": 3, "label": "✅ Done", "custom_id": f"ticket:done:{ticket_id}"},
        {"type": 2, "style": 2, "label": "🔍 Needs Review", "custom_id": f"ticket:review:{ticket_id}"},
        {"type": 2, "style": 2, "label": "📝 Add Note", "custom_id": f"ticket:note:{ticket_id}"},
        {"type": 2, "style": 1, "label": "💬 Reply", "custom_id": f"ticket:reply:{ticket_id}"},
    ]}]


async def translate_english(text):
    if not text:
        return "(media only)"
    from deep_translator import GoogleTranslator
    return await asyncio.to_thread(GoogleTranslator(source="auto", target="en", proxies=proxy_map()).translate, text[:4500])


async def publish_ticket(ticket_id, category, original, media_bytes=None, filename=None):
    target = DISCORD_BUGS_CHANNEL_ID if category == "bug" else DISCORD_SUGGESTIONS_CHANNEL_ID
    if not target or not DISCORD_BOT_TOKEN:
        raise RuntimeError("Discord channel or bot token is not configured")
    translated = original
    try:
        translated = await translate_english(original)
    except Exception:
        log.exception("Translation failed for ticket %s", ticket_id)
        translated = "(translation unavailable)"
    await update_discord_ticket(ticket_id, translated_text=translated)
    ticket = await get_discord_ticket(ticket_id)
    payload = {"embeds": [_embed(ticket)], "components": _components(ticket_id)}
    if media_bytes:
        form = aiohttp.FormData()
        form.add_field("payload_json", json.dumps(payload), content_type="application/json")
        form.add_field("files[0]", media_bytes, filename=filename or "attachment.bin", content_type="application/octet-stream")
        result = await discord_request("POST", f"/channels/{target}/messages", data=form)
    else:
        result = await discord_request("POST", f"/channels/{target}/messages", json_data=payload)
    await update_discord_ticket(ticket_id, discord_channel_id=int(target), discord_message_id=int(result["id"]))


async def _edit_ticket(ticket_id):
    ticket = await get_discord_ticket(ticket_id)
    if not ticket or not ticket[8] or not ticket[7]:
        return
    await discord_request("PATCH", f"/channels/{ticket[7]}/messages/{ticket[8]}", json_data={"embeds": [_embed(ticket)], "components": _components(ticket_id)})


async def _private_message(user_id, text):
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from config import BOT_TOKEN
    session = AiohttpSession(proxy=PROXY_URL or None)
    try:
        bot = Bot(BOT_TOKEN, session=session)
        await bot.send_message(user_id, text[:4000])
    finally:
        await session.close()


async def _complete_modal(interaction, content):
    url = f"{API}/webhooks/{interaction['application_id']}/{interaction['token']}/messages/@original"
    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.patch(url, json={"content": content}, proxy=PROXY_URL or None) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"Discord interaction completion failed: {resp.status}")


async def _process_action(kind, ticket_id, interaction, value=""):
    ticket = await get_discord_ticket(ticket_id)
    if not ticket:
        return
    if kind in {"done", "review"}:
        status = "Done" if kind == "done" else "Needs Review"
        await update_discord_ticket(ticket_id, status=status)
        await _edit_ticket(ticket_id)
        await _private_message(ticket[1], f"Support update for ticket #{ticket_id}: {status}.")
    elif kind == "note":
        await update_discord_ticket(ticket_id, admin_note=value)
        await _edit_ticket(ticket_id)
    elif kind == "reply":
        try:
            translated_reply = await translate_english(value)
        except Exception:
            translated_reply = "(translation unavailable)"
        await _private_message(ticket[1], f"Support Team · ticket #{ticket_id}\nOriginal: {value}\nEnglish: {translated_reply}")


def _background(coro):
    def runner():
        with _action_lock:
            try:
                asyncio.run(coro)
            except Exception:
                log.exception("Deferred Discord bridge work failed")
            finally:
                time.sleep(3)
    threading.Thread(target=runner, daemon=True).start()


def verify_request(public_key, timestamp, signature, body):
    try:
        VerifyKey(bytes.fromhex(public_key)).verify(timestamp.encode() + body, bytes.fromhex(signature))
        return True
    except (ValueError, BadSignatureError, AttributeError):
        return False


def handle_interaction(payload):
    if payload.get("type") == 1:
        return {"type": 1}
    data = payload.get("data", {})
    custom = data.get("custom_id", "")
    if custom.startswith(("ticket:", "ticketmodal:")):
        member = payload.get("member", {})
        try:
            permissions = int(member.get("permissions", "0"))
        except (TypeError, ValueError):
            permissions = 0
        if not permissions & (0x8 | 0x2000):
            return {"type": 4, "data": {"content": "You need Manage Messages or Administrator permission to manage support tickets.", "flags": 64}}
    if payload.get("type") == 3 and custom.startswith("ticket:"):
        _, action, raw_id = custom.split(":", 2)
        ticket_id = int(raw_id)
        if action in {"note", "reply"}:
            title = "Add Note" if action == "note" else "Reply to User"
            return {"type": 9, "data": {"custom_id": f"ticketmodal:{action}:{ticket_id}", "title": title, "components": [{"type": 1, "components": [{"type": 4, "custom_id": "text", "label": title, "style": 2, "min_length": 1, "max_length": 1500, "required": True}]}]}}
        _background(_process_action(action, ticket_id, payload))
        return {"type": 6}
    if payload.get("type") == 5 and custom.startswith("ticketmodal:"):
        _, action, raw_id = custom.split(":", 2)
        value = data.get("components", [{}])[0].get("components", [{}])[0].get("value", "")
        async def process_modal():
            await _process_action(action, int(raw_id), payload, value)
            await _complete_modal(payload, "Note saved." if action == "note" else "Reply sent privately to the Telegram user.")
        _background(process_modal())
        return {"type": 5, "data": {"flags": 64}}
    return {"type": 4, "data": {"content": "Unsupported interaction.", "flags": 64}}
