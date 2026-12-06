"""Telegram intake wizard for Discord-routed support tickets."""
from html import escape
from io import BytesIO
import logging

from aiogram import F, Bot, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message

from config import REPORTS_CHANNEL_ID
from database import create_discord_ticket, get_language, register_user
from discord_bridge import publish_ticket
from handlers import _post_anonymous_report
from keyboards import language_keyboard
from safe_callbacks import safe_answer

log = logging.getLogger(__name__)
router = Router(name="discord-support-bridge")


class Intake(StatesGroup):
    plato_id = State()
    description = State()


@router.message(F.text.startswith("/start"), F.chat.type == "private")
async def reset_intake_on_start(message: Message, state: FSMContext):
    await state.clear()
    await register_user(message.from_user.id)
    await message.answer(
        "<b>اختر اللغة / Choose your language</b>",
        reply_to_message_id=message.message_id,
        reply_markup=language_keyboard(show_back=False),
    )


@router.callback_query(F.data.in_({"report:bug", "report:suggestion", "report:general"}))
async def start_intake(callback: CallbackQuery, state: FSMContext):
    lang = await get_language(callback.from_user.id) or "en"
    category = callback.data.split(":", 1)[1]
    await state.clear()
    await state.update_data(category=category, language=lang)
    await state.set_state(Intake.plato_id)
    await safe_answer(callback)
    await callback.message.edit_text("أرسل Plato ID الخاص بك:" if lang == "ar" else "Please enter your Plato ID:")


@router.message(Intake.plato_id, F.chat.type == "private")
async def receive_plato(message: Message, state: FSMContext):
    lang = (await state.get_data()).get("language", "en")
    if not message.text or len(message.text.strip()) > 100:
        await message.answer("أرسل Plato ID نصيًا (حتى 100 حرف)." if lang == "ar" else "Send your Plato ID as text (up to 100 characters).")
        return
    await state.update_data(plato_id=message.text.strip())
    await state.set_state(Intake.description)
    await message.answer("أرسل وصف البلاغ كنص، ويمكنك إرفاق صورة/فيديو." if lang == "ar" else "Send the report description; you may attach a photo/video with it.")


@router.message(Intake.description, F.chat.type == "private")
async def receive_description(message: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    lang = data.get("language", "en")
    text = (message.text or message.caption or "").strip()
    media = None
    filename = None
    file_id = None
    if message.photo:
        file_id, filename = message.photo[-1].file_id, "report.jpg"
    elif message.video:
        file_id, filename = message.video.file_id, message.video.file_name or "report.mp4"
    elif message.document and (message.document.mime_type or "").startswith(("image/", "video/")):
        file_id, filename = message.document.file_id, message.document.file_name or "report.bin"
    if not text and not file_id:
        await message.answer("أرسل وصفًا نصيًا أو صورة/فيديو مع تعليق." if lang == "ar" else "Please send text or a photo/video with a caption.")
        return
    if not REPORTS_CHANNEL_ID:
        await message.answer("وجهة التقارير غير مضبوطة." if lang == "ar" else "The Telegram reports channel is not configured.")
        await state.clear()
        return

    try:
        if file_id:
            media = BytesIO()
            await bot.download(file_id, destination=media)
            media.seek(0)
        category = data["category"]
        ticket_id = await create_discord_ticket(
            message.from_user.id, message.from_user.username or "", data["plato_id"], category, text
        )
        await publish_ticket(ticket_id, category, text, media, filename)
        category_label = {
            "bug": ("مشكلة تقنية", "Bug report"),
            "suggestion": ("اقتراح", "Suggestion"),
            "general": ("بلاغ عام", "General report"),
        }[category]
        content = escape(text or "(media attached)")
        card = (
            f"<b>{category_label[0] if lang == 'ar' else category_label[1]} · #{ticket_id}</b>\n"
            f"<b>Plato ID:</b> {escape(data['plato_id'])}\n"
            f"<b>{'الوصف' if lang == 'ar' else 'Description'}:</b> {content}"
        )
        await _post_anonymous_report(bot, message, card, category)
    except Exception:
        log.exception("Could not complete Discord/Telegram delivery for a report")
        await message.answer("تعذر الإرسال إلى وجهات الدعم حاليًا. حاول مجددًا لاحقًا." if lang == "ar" else "Submission could not be delivered to the support channels. Please try again later.")
        await state.clear()
        return

    await message.answer((f"تم إرسال البلاغ #{ticket_id} إلى فريق الدعم، شكرًا لك." if lang == "ar" else f"Your ticket #{ticket_id} was sent to the support team. Thank you."))
    await state.clear()
