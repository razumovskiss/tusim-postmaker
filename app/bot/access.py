import re

from aiogram.types import CallbackQuery, Message


def private_actor(event: Message | CallbackQuery) -> bool:
    user = event.from_user
    message = event.message if isinstance(event, CallbackQuery) else event
    return bool(
        user and not user.is_bot and 0 < user.id < 2**52
        and isinstance(message, Message) and message.chat.type == "private"
        and message.chat.id == user.id and message.sender_chat is None
        and message.business_connection_id is None
    )


def command_name(message: Message) -> str:
    text = (message.text or message.caption or "").lstrip()
    return text.split(maxsplit=1)[0].split("@", 1)[0] if text.startswith("/") else ""


def direct_command(message: Message) -> bool:
    return bool(
        private_actor(message) and message.text and message.text.startswith("/")
        and message.forward_origin is None and not message.is_automatic_forward
        and message.via_bot is None
    )


def telegram_id(value: str) -> int | None:
    if not re.fullmatch(r"[1-9][0-9]{0,15}", value):
        return None
    result = int(value)
    return result if result < 2**52 else None
