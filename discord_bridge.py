"""Sequential Discord support bridge; interactions are authenticated and acknowledged first."""
import asyncio
from html import unescape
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
    proxy = (PROXY_URL or "").strip()
    if proxy and "://" not in proxy:
        proxy = "http://" + proxy
    return {"http": proxy, "https": proxy} if proxy else None


def _proxy_url():
    mapping = proxy_map()
    return mapping["https"] if mapping else None


async def discord_request(method, path, *, json_data=None, data=None, data_factory=None, headers=None):
    h = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}", "User-Agent": "CommunitySupportBridge/1.0"}
    if headers:
        h.update(headers)
    timeout = aiohttp.ClientTimeout(total=25)
    for attempt in range(5):
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                request_data = data_factory() if data_factory else data
                async with session.request(method, API + path, json=json_data, data=request_data, headers=h, proxy=_proxy_url()) as resp:
                    body = await resp.text()
                    if resp.status in {429, 502, 503, 504} and attempt < 4:
                        retry_after = resp.headers.get("Retry-After", "") if resp.status == 429 else ""
                        try:
                            delay = max(0.5 * (attempt + 1), float(retry_after))
                        except ValueError:
                            delay = 0.5 * (attempt + 1)
                        await asyncio.sleep(delay)
                        continue
                    if resp.status >= 300:
                        raise RuntimeError(f"Discord API {resp.status}: {body[:300]}")
                    return json.loads(body) if body else None
        except aiohttp.ClientError:
            if attempt == 4:
                raise
            await asyncio.sleep(0.5 * (attempt + 1))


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
    if text.isascii():
        return text
    source_text = text[:4500]

    timeout = aiohttp.ClientTimeout(total=20)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    }
    primary_params = {
        "q": source_text,
        "langpair": "ar|en",
        "de": "bridge-bot@plato-community.org",
    }
    for attempt in range(3):
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                async with session.get(
                    "https://api.mymemory.translated.net/get",
                    params=primary_params,
                    proxy=_proxy_url(),
                ) as response:
                    if response.status in {429, 502, 503, 504}:
                        if attempt < 2:
                            await asyncio.sleep(0.5 * (attempt + 1))
                            continue
                        break
                    if response.status >= 400:
                        log.warning("MyMemory returned HTTP %s", response.status)
                        break
                    payload = await response.json(content_type=None)
            provider_status = int(payload.get("responseStatus", 200))
            if provider_status in {429, 502, 503, 504}:
                if attempt < 2:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                break
            if provider_status != 200:
                log.warning("MyMemory provider status %s", provider_status)
                break
            result = unescape(payload.get("responseData", {}).get("translatedText", "")).strip()
            if result:
                return result
            log.warning("MyMemory returned an empty translation")
            break
        except aiohttp.ClientError as exc:
            log.warning("MyMemory attempt %s/3 failed", attempt + 1, exc_info=True)
            status = getattr(exc, "status", None)
            if status is not None and status not in {429, 502, 503, 504}:
                break
            if attempt < 2:
                await asyncio.sleep(0.5 * (attempt + 1))
        except Exception:
            log.warning("Could not parse the MyMemory translation response", exc_info=True)
            break

    fallbacks = [
        (
            "https://clients5.google.com/translate_a/t",
            {"client": "dict-chrome-ex", "sl": "auto", "tl": "en", "q": source_text},
            "chrome",
        ),
        (
            "https://translate.googleapis.com/translate_a/single",
            {"client": "gtx", "sl": "auto", "tl": "en", "dt": "t", "q": source_text},
            "google",
        ),
    ]
    for url, params, service in fallbacks:
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                async with session.get(
                    url,
                    params=params,
                    proxy=_proxy_url(),
                ) as response:
                    response.raise_for_status()
                    payload = await response.json(content_type=None)
            if isinstance(payload, dict):
                translated = payload.get("sentences", [{}])[0].get("trans", "")
            elif isinstance(payload, list) and payload:
                if isinstance(payload[0], str):
                    translated = payload[0]
                else:
                    segments = payload[0] if isinstance(payload[0], list) else []
                    if segments and isinstance(segments[0], list):
                        translated = "".join(str(part[0]) for part in segments if part and part[0])
                    else:
                        translated = "".join(str(part) for part in segments if isinstance(part, str))
            else:
                translated = ""
            if translated:
                return translated
        except Exception:
            log.warning("%s translation fallback failed", service, exc_info=True)
    log.warning("All translation services failed; retaining original report text")
    return source_text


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
        file_payload = media_bytes.getvalue() if hasattr(media_bytes, "getvalue") else media_bytes
        def make_form():
            form = aiohttp.FormData()
            form.add_field("payload_json", json.dumps(payload), content_type="application/json")
            form.add_field("files[0]", file_payload, filename=filename or "attachment.bin", content_type="application/octet-stream")
            return form
        result = await discord_request("POST", f"/channels/{target}/messages", data_factory=make_form)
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
    from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
    from config import BOT_TOKEN
    for attempt in range(5):
        session = AiohttpSession(proxy=_proxy_url())
        try:
            bot = Bot(BOT_TOKEN, session=session)
            await bot.send_message(user_id, text[:4000])
            return
        except (TelegramRetryAfter, TelegramServerError, TelegramNetworkError, aiohttp.ClientError) as exc:
            if attempt == 4:
                raise
            delay = 0.5 * (attempt + 1)
            retry_after = getattr(exc, "retry_after", None)
            if retry_after is not None:
                delay = max(delay, float(retry_after))
            await asyncio.sleep(delay)
        finally:
            await session.close()


async def _complete_modal(interaction, content):
    url = f"{API}/webhooks/{interaction['application_id']}/{interaction['token']}/messages/@original"
    timeout = aiohttp.ClientTimeout(total=20)
    for attempt in range(3):
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.patch(url, json={"content": content}, proxy=_proxy_url()) as resp:
                    if resp.status in {502, 503, 504} and attempt < 2:
                        await asyncio.sleep(0.4 * (attempt + 1))
                        continue
                    if resp.status >= 300:
                        raise RuntimeError(f"Discord interaction completion failed: {resp.status}")
                    return
        except aiohttp.ClientError:
            if attempt == 2:
                raise
            await asyncio.sleep(0.4 * (attempt + 1))


async def _complete_button_with_error(interaction):
    message = interaction.get("message", {})
    channel_id = interaction.get("channel_id")
    message_id = message.get("id")
    if not channel_id or not message_id:
        return
    await discord_request(
        "PATCH",
        f"/channels/{channel_id}/messages/{message_id}",
        json_data={"content": "Could not complete this support action. Please retry."},
    )


async def _process_action(kind, ticket_id, interaction, value=""):
    ticket = await get_discord_ticket(ticket_id)
    if not ticket:
        raise LookupError(f"Ticket #{ticket_id} was not found")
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
        async def process_button():
            try:
                await _process_action(action, ticket_id, payload)
            except Exception:
                log.exception("Deferred ticket button action failed")
                try:
                    await _complete_button_with_error(payload)
                except Exception:
                    log.exception("Could not complete failed ticket button response")
        _background(process_button())
        return {"type": 6}
    if payload.get("type") == 5 and custom.startswith("ticketmodal:"):
        _, action, raw_id = custom.split(":", 2)
        value = data.get("components", [{}])[0].get("components", [{}])[0].get("value", "")
        async def process_modal():
            try:
                await _process_action(action, int(raw_id), payload, value)
                content = "Note saved." if action == "note" else "Reply sent privately to the Telegram user."
            except Exception:
                log.exception("Deferred ticket modal action failed")
                content = "The action could not be completed. Please retry."
            finally:
                try:
                    await _complete_modal(payload, content)
                except Exception:
                    log.exception("Could not complete deferred ticket modal response")
        _background(process_modal())
        return {"type": 5, "data": {"flags": 64}}
    return {"type": 4, "data": {"content": "Unsupported interaction.", "flags": 64}}
