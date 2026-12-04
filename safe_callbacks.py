"""Helpers for callback queries that may have expired during cold starts."""

import logging

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery

logger = logging.getLogger(__name__)
_original_answer = CallbackQuery.answer


async def _answer_safely(
    callback: CallbackQuery,
    text: str | None = None,
    show_alert: bool = False,
    url: str | None = None,
    cache_time: int = 0,
) -> bool:
    """Compatibility guard for existing direct callback.answer calls."""
    try:
        return await _original_answer(
            callback, text=text, show_alert=show_alert, url=url, cache_time=cache_time
        )
    except TelegramBadRequest as exc:
        error = str(exc).lower()
        if "query is too old" in error or "query id is invalid" in error or "query_id_invalid" in error:
            logger.info("Ignoring expired callback query: %s", exc)
            return False
        raise


# Existing callback handlers call callback.answer directly. Guarding the model
# method ensures a stale acknowledgement cannot abort their remaining work.
CallbackQuery.answer = _answer_safely


async def safe_answer(
    callback: CallbackQuery, text: str | None = None, show_alert: bool = False
) -> None:
    """Answer a callback when possible; expired callback IDs must not stop handlers."""
    try:
        await callback.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest as exc:
        error = str(exc).lower()
        if "query is too old" in error or "query id is invalid" in error or "query_id_invalid" in error:
            logger.info("Ignoring expired callback query: %s", exc)
            return
        raise
