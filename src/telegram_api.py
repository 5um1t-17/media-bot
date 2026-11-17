"""Telegram Bot API client construction and token validation."""

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.exceptions import TelegramAPIError

from src.config import settings


def create_bot(token: str) -> Bot:
    session = None
    if settings.telegram_api_base_url:
        api = TelegramAPIServer.from_base(
            settings.telegram_api_base_url,
            is_local=settings.telegram_api_local,
        )
        session = AiohttpSession(api=api)
    return Bot(token=token, session=session)


async def validate_bot_token(token: str):
    bot = create_bot(token)
    try:
        return await bot.get_me()
    except (TelegramAPIError, ValueError):
        raise
    finally:
        await bot.session.close()
