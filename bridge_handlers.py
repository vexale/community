"""Telegram intake wizard for Discord-routed reports and anonymous dev notes."""
import asyncio
from html import escape
from io import BytesIO
import logging

from aiogram import F, Bot, Router
from aiogram.enums import ParseMode
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from config import DEV_NOTE_CHANNEL_ID, REPORTS_CHANNEL_ID
from database import (
    claim_album_items, create_discord_ticket, delete_album_items, get_language,
    get_setting, list_custom_items, register_user, release_album_items, save_ticket,
    stage_album_item, submission_wait_seconds,
)
from discord_bridge import notify_owner, publish_ticket
from handlers import _main_text, _post_anonymous_report
from keyboards import (
    flow_back_keyboard,
    main_menu_keyboard,
    main_menu_return_keyboard,
    note_to_dev_keyboard,
)
from safe_callbacks import safe_answer

log = logging.getLogger(__name__)
router = Router(name="discord-support-bridge")


class Intake(StatesGroup):
    plato_id = State()
    description = State()
    dev_note = State()


NOTE_TO_DEV_PROMPTS = {
    "ar": "اكتب رسالتك أو اقتراحك للمطور مباشرة (يمكنك إرفاق صورة أو فيديو):",
    "en": "Type your message or note for the developer directly (you may attach a photo or video):",
}


def _submission_media(message: Message) -> tuple[str | None, str | None]:
    if message.photo:
        return message.photo[-1].file_id, "report.jpg"
    if message.video:
        return message.video.file_id, message.video.file_name or "report.mp4"
    if message.document and (message.document.mime_type or "").startswith(("image/", "video/")):
        return message.document.file_id, message.document.file_name or "report.bin"
    return None, None


def _submission_media_type(message: Message) -> str | None:
    if message.photo:
        return "photo"
    if message.video:
        return "video"
    return None


async def _send_main_menu(message: Message, language: str) -> None:
    items = await list_custom_items()
    await message.answer(
        _main_text(language),
        reply_markup=main_menu_keyboard(language, items=items),
    )


@router.message(F.text.startswith("/start"), F.chat.type == "private")
async def reset_intake_on_start(message: Message, state: FSMContext):
    await state.clear()
    await register_user(message.from_user.id)
    language = await get_language(message.from_user.id) or "en"
    await _send_main_menu(message, language)


@router.message(
    StateFilter(Intake.plato_id, Intake.description, Intake.dev_note),
    F.text.startswith("/"),
    F.chat.type == "private",
)
async def clear_intake_for_command(message: Message, state: FSMContext):
    """Never let a slash command become a Plato ID, report body, or dev note."""
    await state.clear()
    language = await get_language(message.from_user.id) or "en"
    await _send_main_menu(message, language)


@router.callback_query(F.data.in_({"report:bug", "report:suggestion", "report:general"}))
async def start_intake(callback: CallbackQuery, state: FSMContext):
    language = await get_language(callback.from_user.id) or "en"
    category = callback.data.split(":", 1)[1]
    if await get_setting("maintenance_mode", "0") == "1":
        await state.clear()
        await safe_answer(callback)
        await callback.message.edit_text(
            "النظام تحت الصيانة حاليًا. حاول لاحقًا." if language == "ar" else "The system is currently under maintenance. Please try again later.",
            reply_markup=main_menu_return_keyboard(language),
        )
        return
    await state.clear()
    await state.update_data(category=category, language=language)
    await state.set_state(Intake.plato_id)
    await safe_answer(callback)
    await callback.message.edit_text(
        "أرسل Plato ID الخاص بك:" if language == "ar" else "Please enter your Plato ID:",
        reply_markup=flow_back_keyboard(language),
    )


@router.message(Intake.plato_id, F.chat.type == "private", ~F.text.startswith("/"))
async def receive_plato(message: Message, state: FSMContext):
    language = (await state.get_data()).get("language", "en")
    if not message.text or len(message.text.strip()) > 100:
        await message.answer(
            "أرسل Plato ID نصيًا (حتى 100 حرف)." if language == "ar" else "Send your Plato ID as text (up to 100 characters).",
            reply_markup=flow_back_keyboard(language),
        )
        return
    await state.update_data(plato_id=message.text.strip())
    await state.set_state(Intake.description)
    await message.answer(
        "أرسل وصف البلاغ كنص، ويمكنك إرفاق صورة/فيديو." if language == "ar" else "Send the report description; you may attach a photo/video with it.",
        reply_markup=flow_back_keyboard(language),
    )


@router.message(Intake.description, F.chat.type == "private", ~F.text.startswith("/"))
async def receive_description(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    language = data.get("language", "en")
    if await get_setting("maintenance_mode", "0") == "1":
        await state.clear()
        await message.answer(
            "النظام تحت الصيانة حاليًا. حاول لاحقًا." if language == "ar" else "The system is currently under maintenance. Please try again later.",
            reply_markup=main_menu_return_keyboard(language),
        )
        return
    text = (message.text or message.caption or "").strip()
    file_id, filename = _submission_media(message)
    if not text and not file_id:
        await message.answer(
            "أرسل وصفًا نصيًا أو صورة/فيديو مع تعليق." if language == "ar" else "Please send text or a photo/video with a caption.",
            reply_markup=flow_back_keyboard(language),
        )
        return
    if not REPORTS_CHANNEL_ID:
        await message.answer("وجهة التقارير غير مضبوطة." if language == "ar" else "The Telegram reports channel is not configured.")
        await state.clear()
        return

    album_items = None
    album_key = None
    if message.media_group_id and _submission_media_type(message):
        media_type = _submission_media_type(message)
        file_id, filename = _submission_media(message)
        album_key = f"{message.chat.id}:{message.media_group_id}"
        await stage_album_item(
            album_key=album_key,
            chat_id=message.chat.id,
            message_id=message.message_id,
            user_id=message.from_user.id,
            username=message.from_user.username or "",
            category=data["category"],
            plato_id=data["plato_id"],
            language=language,
            caption=(message.caption or "").strip(),
            file_id=file_id or "",
            filename=filename or "report.bin",
            media_type=media_type,
        )
        await asyncio.sleep(1.2)
        album_items = await claim_album_items(album_key)
        if not album_items:
            return
        text = next((row[8] for row in album_items if row[8]), "")
        file_id = album_items[0][9]
        filename = album_items[0][10]

    wait_seconds = await submission_wait_seconds(message.from_user.id)
    if wait_seconds:
        if album_key:
            await release_album_items(album_key)
        minutes, seconds = divmod(wait_seconds, 60)
        wait_text = f"{minutes}m {seconds}s" if minutes else f"{seconds}s"
        await state.clear()
        await message.answer(
            f"يرجى الانتظار {wait_text} قبل إرسال بلاغ آخر." if language == "ar" else f"Please wait {wait_text} before submitting another ticket.",
            reply_markup=main_menu_return_keyboard(language),
        )
        return

    try:
        media = [] if album_items else None
        if album_items:
            for item in album_items:
                buffer = BytesIO()
                await bot.download(item[9], destination=buffer)
                buffer.seek(0)
                media.append((buffer, item[10]))
        elif file_id:
            media = BytesIO()
            await bot.download(file_id, destination=media)
            media.seek(0)
        category = data["category"]
        ticket_id = await create_discord_ticket(
            message.from_user.id,
            message.from_user.username or "",
            data["plato_id"],
            category,
            text,
        )
        await publish_ticket(ticket_id, category, text, media, filename)
        category_label = {
            "bug": ("مشكلة تقنية", "Bug report"),
            "suggestion": ("اقتراح", "Suggestion"),
            "general": ("بلاغ عام", "General report"),
        }[category]
        card = (
            f"<b>{category_label[0] if language == 'ar' else category_label[1]} · #{ticket_id}</b>\n"
            f"<b>Plato ID:</b> {escape(data['plato_id'])}\n"
            f"<b>{'الوصف' if language == 'ar' else 'Description'}:</b> {escape(text or '(media attached)')}"
        )
        await _post_anonymous_report(bot, message, card, category, media_items=album_items)
        if album_key:
            await delete_album_items(album_key)
    except Exception:
        log.exception("Could not complete Discord/Telegram delivery for a report")
        try:
            await notify_owner(f"Silent alert: ticket delivery failed for category {data.get('category', 'unknown')}.")
        except Exception:
            log.exception("Could not send the ticket delivery alert")
        if album_key:
            await release_album_items(album_key)
        await state.clear()
        await message.answer(
            "تعذر الإرسال إلى وجهات الدعم حاليًا. حاول مجددًا لاحقًا." if language == "ar" else "Submission could not be delivered to the support channels. Please try again later.",
            reply_markup=main_menu_return_keyboard(language),
        )
        return

    await state.clear()
    category_label = {
        "bug": ("مشكلة تقنية", "Bug / Issue"),
        "suggestion": ("اقتراح", "Suggestion"),
        "general": ("ملاحظات عامة", "General Feedback"),
    }[data["category"]]
    await message.answer(
        f"تم إرسال {category_label[0]} #{ticket_id} إلى فريق الدعم، شكرًا لك." if language == "ar" else f"Your {category_label[1]} ticket #{ticket_id} was sent to the support team. Thank you.",
        reply_markup=main_menu_return_keyboard(language),
    )


@router.callback_query(F.data == "report:dev_note")
async def start_dev_note(callback: CallbackQuery, state: FSMContext):
    language = await get_language(callback.from_user.id) or "en"
    await state.clear()
    await state.update_data(language=language)
    await state.set_state(Intake.dev_note)
    await safe_answer(callback)
    await callback.message.edit_text(
        NOTE_TO_DEV_PROMPTS[language],
        parse_mode=ParseMode.HTML,
        reply_markup=note_to_dev_keyboard(language),
    )


@router.message(Intake.dev_note, F.chat.type == "private", ~F.text.startswith("/"))
async def receive_dev_note(message: Message, state: FSMContext, bot: Bot):
    language = (await state.get_data()).get("language", "en")
    file_id, _filename = _submission_media(message)
    if not message.text and not message.caption and not file_id:
        await message.answer(
            NOTE_TO_DEV_PROMPTS[language],
            parse_mode=ParseMode.HTML,
            reply_markup=note_to_dev_keyboard(language),
        )
        return

    target_channel_id = DEV_NOTE_CHANNEL_ID or REPORTS_CHANNEL_ID
    if not target_channel_id:
        await state.clear()
        await message.answer(
            "وجهة رسائل المطور غير مضبوطة." if language == "ar" else "The developer-note channel is not configured.",
            reply_markup=main_menu_return_keyboard(language),
        )
        return

    try:
        # Both the label and copied content are bot-authored posts, mapped for replies.
        label_post = await bot.send_message(target_channel_id, "#NoteToDev")
        await save_ticket(label_post.message_id, target_channel_id, message.from_user.id, "dev_note")
        copied_post = await bot.copy_message(target_channel_id, message.chat.id, message.message_id)
        await save_ticket(copied_post.message_id, target_channel_id, message.from_user.id, "dev_note")
    except Exception:
        log.exception("Could not deliver anonymous developer note")
        await state.clear()
        await message.answer(
            "تعذر إرسال رسالتك للمطور حاليًا. حاول مجددًا لاحقًا." if language == "ar" else "Could not send your note to the developer right now. Please try again later.",
            reply_markup=main_menu_return_keyboard(language),
        )
        return

    await state.clear()
    await message.answer(
        "تم إرسال رسالتك للمطور بنجاح." if language == "ar" else "Your message was sent to the developer.",
        reply_markup=main_menu_return_keyboard(language),
    )
