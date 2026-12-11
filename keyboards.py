"""Inline-only keyboard builders for the community bot."""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from texts import TEXTS

PLATO_COMMUNITY_URL = "https://t.me/PlatoTele"


def language_keyboard(show_back: bool = True, back_language: str = "en") -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="العربية", callback_data="language:ar"),
        InlineKeyboardButton(text="English", callback_data="language:en"),
    )
    if show_back:
        back_text = "• رجوع •" if back_language == "ar" else "• Back •"
        builder.row(InlineKeyboardButton(text=back_text, callback_data="nav:main"))
    return builder.as_markup()


def main_menu_keyboard(language: str, channels: list[tuple[int, str, str, int]] | None = None, items: list[tuple[int, str, str, str | None, int]] | None = None) -> InlineKeyboardMarkup:
    t = TEXTS[language]["buttons"]
    builder = InlineKeyboardBuilder()

    # One full-width community link at the top.
    builder.row(InlineKeyboardButton(text=t["plato_community"], url=PLATO_COMMUNITY_URL))

    # Three primary report routes share a row.
    builder.row(
        InlineKeyboardButton(text=t["bugs"], callback_data="report:bug"),
        InlineKeyboardButton(text=t["suggestions"], callback_data="report:suggestion"),
        InlineKeyboardButton(text=t["general"], callback_data="report:general"),
    )

    # list_custom_items() is already ordered by sort_order; preserve it in pairs.
    ordered_items = items or []
    for index in range(0, len(ordered_items), 2):
        pair = ordered_items[index:index + 2]
        builder.row(*[
            InlineKeyboardButton(text=title, callback_data=f"item:open:{item_id}")
            for item_id, title, _mode, _url, _order in pair
        ])

    # Developer note and language controls share the bottom row.
    builder.row(
        InlineKeyboardButton(text=t["note_to_dev"], callback_data="report:dev_note"),
        InlineKeyboardButton(text=t["language"], callback_data="nav:language"),
    )
    return builder.as_markup()


def flow_back_keyboard(language: str) -> InlineKeyboardMarkup:
    label = "رجوع" if language == "ar" else "Back"
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, callback_data="nav:main")
    ]])


def note_to_dev_keyboard(language: str) -> InlineKeyboardMarkup:
    discord_label = "مراسلة المطور على ديسكورد" if language == "ar" else "Message Dev on Discord"
    back_label = "رجوع" if language == "ar" else "Back"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=discord_label, url="https://discord.com/users/1571504296766472416")],
        [InlineKeyboardButton(text=back_label, callback_data="nav:main")],
    ])


def main_menu_return_keyboard(language: str) -> InlineKeyboardMarkup:
    label = "القائمة الرئيسية" if language == "ar" else "Main Menu"
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, callback_data="nav:main")
    ]])


def continue_keyboard(language: str) -> InlineKeyboardMarkup:
    label = "إكمال" if language == "ar" else "Continue"
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=label, callback_data="nav:continue")
    ]])


def back_keyboard(language: str, extra_buttons: list[tuple[str, str]] | None = None) -> InlineKeyboardMarkup:
    """Return a submenu keyboard with a localized back button."""
    builder = InlineKeyboardBuilder()
    for text, callback_data in extra_buttons or []:
        builder.row(InlineKeyboardButton(text=text, callback_data=callback_data))
    back_text = "• رجوع •" if language == "ar" else "• Back •"
    builder.row(InlineKeyboardButton(text=back_text, callback_data="nav:main"))
    return builder.as_markup()


def bug_platform_keyboard(language: str) -> InlineKeyboardMarkup:
    t = TEXTS[language]["buttons"]
    return back_keyboard(
        language,
        [(t["report_android"], "bug:android"), (t["report_ios"], "bug:ios")],
    )


def wizard_keyboard(language: str) -> InlineKeyboardMarkup:
    return back_keyboard(language, [(TEXTS[language]["buttons"]["cancel"], "nav:main")])
