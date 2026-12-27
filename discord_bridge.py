"""Sequential Discord support bridge; interactions are authenticated and acknowledged first."""
import asyncio
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone

import aiohttp
from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

from config import DISCORD_BOT_TOKEN, DISCORD_BUGS_CHANNEL_ID, DISCORD_GENERAL_CHANNEL_ID, DISCORD_PUBLIC_KEY, DISCORD_SUGGESTIONS_CHANNEL_ID, OWNER_IDS, PROXY_URL
from database import create_discord_ticket, get_discord_ticket, get_language, update_discord_ticket

log = logging.getLogger(__name__)
API = "https://discord.com/api/v10"
_action_lock = threading.Lock()
INITIAL_EMBED_COLOR = 0xED4245
ACTIONED_EMBED_COLOR = 0x5865F2


def proxy_map():
    proxy = (PROXY_URL or "").strip()
    if proxy and "://" not in proxy:
        proxy = "http://" + proxy
    return {"http": proxy, "https": proxy} if proxy else None


def _proxy_url():
    mapping = proxy_map()
    return mapping["https"] if mapping else None


def _retryable_network_error(exc):
    if isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, OSError)):
        return True
    message = str(exc).lower()
    return any(marker in message for marker in ("429", "502", "503", "504", "proxy"))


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
                    if resp.status in {429, 502, 503, 504}:
                        if attempt == 4:
                            await notify_owner(f"Discord connection alert: API {resp.status} during {method}.")
                            raise RuntimeError(f"Discord API {resp.status}: {body[:300]}")
                        retry_after = resp.headers.get("Retry-After", "") if resp.status == 429 else ""
                        try:
                            delay = max(0.4 * (attempt + 1), float(retry_after))
                        except ValueError:
                            delay = 0.4 * (attempt + 1)
                        await asyncio.sleep(delay)
                        continue
                    if resp.status >= 300:
                        raise RuntimeError(f"Discord API {resp.status}: {body[:300]}")
                    return json.loads(body) if body else None
        except Exception as exc:
            if not _retryable_network_error(exc) or attempt == 4:
                if attempt == 4 and not str(exc).startswith("Discord API "):
                    await notify_owner(f"Discord connection alert: {type(exc).__name__} during {method}.")
                raise
            await asyncio.sleep(0.4 * (attempt + 1))


def _embed(ticket):
    tid, tg_user, username, plato, category, original, translated, channel, message, status, note, created, activity_log = ticket
    fields = [
        {"name": "Ticket", "value": f"#{tid}", "inline": True},
        {"name": "Plato ID", "value": str(plato)[:1024], "inline": True},
        {"name": "Status", "value": status, "inline": True},
        {"name": "Report", "value": (original or "(media attached)")[:1024], "inline": False},
    ]
    if translated and translated != original:
        fields.append({"name": "English Translation", "value": translated[:1024], "inline": False})
    if note:
        fields.append({"name": "Admin Note", "value": note[:1024], "inline": False})
    try:
        history = json.loads(activity_log or "[]")
    except (TypeError, ValueError):
        history = []
    lines = []
    for entry in history:
        if not isinstance(entry, dict):
            continue
        action = str(entry.get("action", "Action"))
        leader = str(entry.get("leader", "Leader"))
        timestamp = str(entry.get("time", ""))
        detail = entry.get("text")
        suffix = f" — {str(detail).replace(chr(10), ' ')[:700]}" if detail else ""
        lines.append(f"{action}: {leader}{suffix} · {timestamp}")
    activity_value = "\n".join(lines) or "No activity yet."
    if len(activity_value) > 1024:
        activity_value = "…\n" + activity_value[-1022:]
    fields.append({"name": "Activity Log", "value": activity_value, "inline": False})
    title = {"bug": "Bug Report", "suggestion": "Suggestion", "general": "General Report"}.get(category, "Support Report")
    color = ACTIONED_EMBED_COLOR if history else INITIAL_EMBED_COLOR
    return {"title": f"{title} · #{tid}", "color": color, "fields": fields, "timestamp": created}


def _components(ticket_id):
    return _components_for_status(ticket_id, "Open")


def _components_for_status(ticket_id, status):
    done = status == "Done"
    return [{"type": 1, "components": [
        {"type": 2, "style": 1, "label": "Reopen" if done else "Done", "custom_id": f"ticket:reopen:{ticket_id}" if done else f"ticket:done:{ticket_id}", "disabled": False},
        {"type": 2, "style": 1, "label": "Needs Review", "custom_id": f"ticket:review:{ticket_id}"},
        {"type": 2, "style": 1, "label": "Add Note", "custom_id": f"ticket:note:{ticket_id}"},
        {"type": 2, "style": 1, "label": "Reply", "custom_id": f"ticket:reply:{ticket_id}"},
    ]}]


def _leader_name(interaction):
    member = interaction.get("member") or {}
    user = member.get("user") or {}
    return (member.get("nick") or user.get("global_name") or user.get("username") or "Leader").strip()[:100]


def _activity_entry(action, leader, text=""):
    return {"action": action, "leader": leader, "text": text[:1500], "time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}


def _append_activity(existing, entry):
    try:
        history = json.loads(existing or "[]")
    except (TypeError, ValueError):
        history = []
    if not isinstance(history, list):
        history = []
    history.append(entry)
    return json.dumps(history, ensure_ascii=False)


def _validate_ticket_message(ticket, interaction):
    message = interaction.get("message") or {}
    if ticket[7] and interaction.get("channel_id") and str(ticket[7]) != str(interaction["channel_id"]):
        raise ValueError("This ticket action came from the wrong channel")
    if ticket[8] and message.get("id") and str(ticket[8]) != str(message["id"]):
        raise ValueError("This ticket action came from an outdated ticket message")


def _reopen_confirmation(ticket_id):
    return [{"type": 1, "components": [
        {"type": 2, "style": 1, "label": "Confirm Reopen", "custom_id": f"ticket:reopen_confirm:{ticket_id}"},
        {"type": 2, "style": 1, "label": "Cancel", "custom_id": f"ticket:reopen_cancel:{ticket_id}"},
    ]}]


async def translate_english(text):
    if not text:
        return "(media only)"

    english_words = {
        "a", "about", "after", "all", "an", "and", "app", "are", "as", "at", "bug",
        "by", "can", "cannot", "click", "crash", "crashes", "does", "error", "fail",
        "feedback", "fix", "for", "from", "general", "get", "has", "have", "help",
        "i", "if", "in", "into", "is", "issue", "it", "login", "make", "my", "need",
        "no", "not", "of", "on", "or", "please", "problem", "report", "server", "should",
        "suggestion", "that", "the", "then", "this", "to", "update", "user", "was", "when",
        "with", "you", "your",
    }
    words = re.findall(r"[a-z]+(?:'[a-z]+)?", text.lower())
    english_ratio = sum(word in english_words for word in words) / len(words) if words else 1.0
    if text.isascii() and english_ratio >= 0.75:
        return text
    source_text = text[:4500]
    timeout = aiohttp.ClientTimeout(total=20)

    urls = []

    def mask_url(match):
        urls.append(match.group(0))
        return f"__URL{len(urls) - 1}__"

    def restore_urls(value):
        for index, url in enumerate(urls):
            value = value.replace(f"__URL{index}__", url)
        return value

    def valid_translation(value):
        return isinstance(value, str) and bool(value.strip()) and not re.search(r"__URL\d+__", value)

    async def request_json(url, params, headers=None):
        for attempt in range(5):
            try:
                async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
                    async with session.get(url, params=params, proxy=_proxy_url()) as response:
                        if response.status >= 400:
                            raise RuntimeError(f"Translation HTTP {response.status}")
                        return await response.json(content_type=None)
            except Exception as exc:
                if not _retryable_network_error(exc) or attempt == 4:
                    log.warning("Translation request failed: %s", exc)
                    return None
                await asyncio.sleep(0.4 * (attempt + 1))
        return None

    # Auto-detection is safe for Arabic, Persian, French, and other languages;
    # do not force Persian or any non-Arabic text through an Arabic source code.
    sl_code = "auto"
    primary = await request_json(
        "https://clients5.google.com/translate_a/t",
        {"client": "at", "sl": sl_code, "tl": "en", "q": source_text},
        headers={"User-Agent": "Mozilla/5.0"},
    )
    translated = None
    if isinstance(primary, list) and primary:
        translated = primary[0]
        if isinstance(translated, list) and translated:
            translated = translated[0]
    if valid_translation(translated):
        return translated.strip()

    masked_text = re.sub(r"https?://[^\s<>\]]+", mask_url, source_text, flags=re.IGNORECASE)
    fallback = await request_json(
        "https://ftapi.pythonanywhere.com/translate",
        {"sl": sl_code, "dl": "en", "text": masked_text},
    )
    translated = fallback.get("destination-text") if isinstance(fallback, dict) else None
    if valid_translation(translated):
        restored = restore_urls(translated.strip())
        if valid_translation(restored) and all(url in restored for url in urls):
            return restored
    log.warning("Both translation endpoints failed; retaining original report text")
    await notify_owner("Silent alert: both translation endpoints failed for a report.")
    return "(translation unavailable)"


async def publish_ticket(ticket_id, category, original, media_bytes=None, filename=None):
    target = {
        "bug": DISCORD_BUGS_CHANNEL_ID,
        "suggestion": DISCORD_SUGGESTIONS_CHANNEL_ID,
        "general": DISCORD_GENERAL_CHANNEL_ID,
    }.get(category)
    if not target or not DISCORD_BOT_TOKEN:
        raise RuntimeError("Discord channel or bot token is not configured")
    translated = original
    try:
        translated = await translate_english(original)
    except Exception as exc:
        log.exception("Translation failed for ticket %s", ticket_id)
        await notify_owner(f"Silent alert: translation failed for ticket #{ticket_id} ({type(exc).__name__}).")
        translated = "(translation unavailable)"
    await update_discord_ticket(ticket_id, translated_text=translated)
    ticket = await get_discord_ticket(ticket_id)
    payload = {"embeds": [_embed(ticket)], "components": _components(ticket_id)}
    if not media_bytes:
        result = await discord_request("POST", f"/channels/{target}/messages", json_data=payload)
    else:
        attachments = media_bytes if isinstance(media_bytes, list) else [(media_bytes, filename or "attachment.bin")]
        chunks = []
        current = []
        current_size = 0
        for item, item_name in attachments:
            file_payload = item.getvalue() if hasattr(item, "getvalue") else item
            if current and (len(current) >= 10 or current_size + len(file_payload) > 24 * 1024 * 1024):
                chunks.append(current)
                current = []
                current_size = 0
            current.append((file_payload, item_name or "attachment.bin"))
            current_size += len(file_payload)
        if current:
            chunks.append(current)

        def make_form(chunk, chunk_payload):
            form = aiohttp.FormData()
            form.add_field("payload_json", json.dumps(chunk_payload), content_type="application/json")
            for index, (file_payload, item_name) in enumerate(chunk):
                form.add_field(
                    f"files[{index}]", file_payload, filename=item_name,
                    content_type="application/octet-stream",
                )
            return form

        result = await discord_request(
            "POST", f"/channels/{target}/messages",
            data_factory=lambda: make_form(chunks[0], payload),
        )
        for chunk in chunks[1:]:
            await discord_request(
                "POST", f"/channels/{target}/messages",
                data_factory=lambda chunk=chunk: make_form(
                    chunk, {"content": f"Additional attachments for ticket #{ticket_id}."}
                ),
            )
    await update_discord_ticket(ticket_id, discord_channel_id=int(target), discord_message_id=int(result["id"]))


async def _edit_ticket(ticket_id):
    ticket = await get_discord_ticket(ticket_id)
    if not ticket or not ticket[8] or not ticket[7]:
        return
    await discord_request("PATCH", f"/channels/{ticket[7]}/messages/{ticket[8]}", json_data={"embeds": [_embed(ticket)], "components": _components_for_status(ticket_id, ticket[9])})


async def _private_message(user_id, text, *, alert_on_failure=True):
    from aiogram import Bot
    from aiogram.client.session.aiohttp import AiohttpSession
    from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter, TelegramServerError
    from config import BOT_TOKEN
    for attempt in range(8):
        session = AiohttpSession(proxy=_proxy_url())
        bot = Bot(BOT_TOKEN, session=session)
        try:
            await bot.send_message(user_id, text[:4000])
            return
        except Exception as exc:
            retryable = isinstance(exc, (TelegramRetryAfter, TelegramServerError, TelegramNetworkError)) or _retryable_network_error(exc)
            if not retryable or attempt == 7:
                if attempt == 7 and alert_on_failure:
                    await notify_owner(f"Silent alert: Telegram private delivery failed ({type(exc).__name__}).")
                raise
            delay = min(5.0, 0.8 * (attempt + 1))
            await asyncio.sleep(delay)
        finally:
            await bot.session.close()


async def notify_owner(text: str) -> None:
    """Send operational alerts only to configured owner chats."""
    for owner_id in OWNER_IDS:
        try:
            await _private_message(owner_id, f"Bot alert\n{text}", alert_on_failure=False)
        except Exception:
            log.exception("Could not deliver a private owner alert")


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
    if kind != "reopen_confirm":
        _validate_ticket_message(ticket, interaction)
    leader = _leader_name(interaction)
    if kind == "done":
        if ticket[9] == "Done":
            raise ValueError("This ticket is already done")
        status = "Done"
        history = _append_activity(ticket[12], _activity_entry("Done", leader))
        await update_discord_ticket(ticket_id, status=status, activity_log=history)
        await _edit_ticket(ticket_id)
        await _private_message(ticket[1], f"Support update for ticket #{ticket_id}: {status}.")
    elif kind == "reopen_confirm":
        if ticket[7] and interaction.get("channel_id") and str(ticket[7]) != str(interaction["channel_id"]):
            raise ValueError("This ticket action came from the wrong channel")
        if ticket[9] != "Done":
            raise ValueError("Only a done ticket can be reopened")
        history = _append_activity(ticket[12], _activity_entry("Reopen", leader))
        await update_discord_ticket(ticket_id, status="Open", activity_log=history)
        await _edit_ticket(ticket_id)
    elif kind == "review":
        history = _append_activity(ticket[12], _activity_entry("Needs Review", leader))
        await update_discord_ticket(ticket_id, status="Needs Review", activity_log=history)
        await _edit_ticket(ticket_id)
    elif kind == "note":
        value = value.strip()
        if not value:
            raise ValueError("The note cannot be empty")
        history = _append_activity(ticket[12], _activity_entry("Add Note", leader, value))
        await update_discord_ticket(ticket_id, admin_note=value, activity_log=history)
        await _edit_ticket(ticket_id)
    elif kind == "reply":
        value = value.strip()
        if not value:
            raise ValueError("The reply cannot be empty")
        history = _append_activity(ticket[12], _activity_entry("Reply", leader, value))
        await update_discord_ticket(ticket_id, activity_log=history)
        await _edit_ticket(ticket_id)
        language = await get_language(ticket[1]) or "en"
        if language == "ar":
            reply_text = f"رد القائد {leader} · التذكرة #{ticket_id}:\n{value}"
        else:
            reply_text = f"Reply from leader {leader} · ticket #{ticket_id}:\n{value}"
        await _private_message(ticket[1], reply_text)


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
        try:
            _, action, raw_id = custom.split(":", 2)
            ticket_id = int(raw_id)
        except (ValueError, TypeError):
            return {"type": 4, "data": {"content": "Invalid ticket action.", "flags": 64}}
        if action == "reopen":
            return {"type": 4, "data": {"content": "Reopening a completed ticket requires confirmation.", "flags": 64, "components": _reopen_confirmation(ticket_id)}}
        if action == "reopen_cancel":
            return {"type": 4, "data": {"content": "Reopen cancelled.", "flags": 64}}
        if action == "reopen_confirm":
            async def process_reopen():
                try:
                    await _process_action("reopen_confirm", ticket_id, payload)
                except Exception:
                    log.exception("Deferred ticket reopen failed")
            _background(process_reopen())
            return {"type": 6}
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
