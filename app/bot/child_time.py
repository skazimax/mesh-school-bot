"""A child's screen-time menu. The wallet and the rules live in parent_ctl on the home server."""

import asyncio
import logging
from typing import Any

import httpx
from aiogram import Bot, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)

from app.config import Settings

logger = logging.getLogger(__name__)
AMOUNTS = (10, 15, 30, 60)
UNAVAILABLE = "Сервис времени сейчас недоступен. Попробуй позже."
TIMEOUT = 40  # applying minutes waits for Family Link to confirm the change


class TimeApiError(Exception):
    """Carries a message that is safe to show to the child."""


class TimeApi:
    def __init__(
        self, url: str, token: str, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.url = url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}
        self.transport = transport

    async def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(
                timeout=TIMEOUT, trust_env=False, transport=self.transport
            ) as client:
                response = await client.request(
                    method, self.url + path, headers=self.headers, json=body
                )
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning("child_time.request failed error=%s", type(exc).__name__)
            raise TimeApiError(UNAVAILABLE) from exc
        if response.status_code == 200:
            return data
        if response.status_code == 409:
            raise TimeApiError(str(data.get("error") or UNAVAILABLE))
        logger.warning("child_time.request failed status=%s", response.status_code)
        raise TimeApiError(UNAVAILABLE)

    async def status(self) -> dict[str, Any]:
        return await self._request("GET", "/api/child/status")

    async def allocate(self, minutes: int) -> dict[str, Any]:
        return await self._request("POST", "/api/child/allocate", {"minutes": minutes})


def render(status: dict[str, Any]) -> str:
    phone = status["phone"]
    lines = [f"⏱ В кошельке: {status['balance']} мин"]
    if status["balance"] < 0:
        lines.append("Сначала долг закроется ежедневными минутами.")
    if phone.get("pending"):
        lines.append("📱 На телефоне или планшете время появится чуть позже.")
    elif phone["available"]:
        if phone.get("remaining") is not None:
            lines.append(f"📱 Телефон: осталось примерно {phone['remaining']} мин")
    else:
        lines.append("📱 Телефон сейчас недоступен")
    tablet = status.get("tablet")
    if tablet and tablet["available"] and not phone.get("pending"):
        if tablet.get("remaining") is not None:
            lines.append(f"📟 Планшет: осталось примерно {tablet['remaining']} мин")
    moonlight = status.get("moonlight")
    if moonlight and moonlight["available"]:
        if moonlight.get("remaining") is not None:
            lines.append(f"🎮 Игры: осталось {moonlight['remaining']} мин")
    elif moonlight:
        lines.append("🎮 Игры сейчас недоступны")
    if status.get("shared", {}).get("remaining"):
        lines.append("Время общее: что потратишь на одном, убавится на другом.")
    if phone.get("closed"):
        lines.append(f"🌙 Сейчас {phone['closed']['title']}, до {phone['closed']['until']}")
    closing = phone.get("closing")
    if closing and closing["in"] <= 60:
        lines.append(f"⏳ Через {closing['in']} мин начнётся {closing['title']}")
    if status.get("paused_until"):
        until = status["paused_until"][11:16]
        lines.append(f"⏸ Родители поставили паузу до {until}")
    if status["blocks"]:
        subjects = ", ".join(block["subject"] for block in status["blocks"])
        lines.append(f"🚫 Блок до {status['blocked_until']}: двойка ({subjects})")
    return "\n".join(lines)


def keyboard(status: dict[str, Any]) -> InlineKeyboardMarkup:
    moonlight = status.get("moonlight") or {}
    can_spend = (
        not status["blocks"]
        and not status.get("paused_until")
        and not status["phone"].get("closed")
        and (status["phone"]["available"] or moonlight.get("available", False))
    )
    closing = status["phone"].get("closing")
    time_left = closing["in"] if closing else None  # more than this could not be used anyway
    rows = []
    row = [
        InlineKeyboardButton(text=f"+{minutes} мин", callback_data=f"time:add:{minutes}")
        for minutes in AMOUNTS
        if can_spend
        and minutes <= status["balance"]
        and (time_left is None or minutes <= time_left)
    ]
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton(text="🔄 Обновить", callback_data="time:refresh")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def set_commands(bot: Bot, children: frozenset[int], base: list[BotCommand]) -> None:
    """A child's menu is the usual one plus /time, without the owner's channel setup."""
    commands = [
        BotCommand(command="time", description="Моё время"),
        *(command for command in base if command.command != "channel"),
    ]
    for chat in children:
        try:
            await bot.set_my_commands(commands, scope=BotCommandScopeChat(chat_id=chat))
        except Exception as exc:
            logger.warning("child_time.menu failed error=%s", type(exc).__name__)


async def set_parent_menu(bot: Bot, parents: frozenset[int], url: str) -> None:
    """The parents' menu button opens the screen-time Mini App."""
    button = MenuButtonWebApp(text="Время", web_app=WebAppInfo(url=url))
    for chat in parents:
        try:
            await bot.set_chat_menu_button(chat_id=chat, menu_button=button)
        except Exception as exc:
            logger.warning("child_time.parent_menu failed error=%s", type(exc).__name__)


def build_router(settings: Settings, api: TimeApi) -> Router:
    """Handles only /time and its buttons; everything else goes on to the main router."""
    router = Router()
    children = settings.child_chats
    busy = asyncio.Lock()  # a double tap must not spend twice

    def is_private(message: Message) -> bool:
        return (
            message.chat.type == "private"
            and message.from_user is not None
            and message.from_user.id == message.chat.id
        )

    def asks_for_time(message: Message) -> bool:
        return is_private(message) and (message.text or "").split("@", 1)[0].strip() == "/time"

    def from_child(message: Message) -> bool:
        return asks_for_time(message) and message.chat.id in children

    def from_stranger_asking(message: Message) -> bool:
        return (
            asks_for_time(message)
            and message.chat.id not in children
            and message.chat.id not in settings.allowed_chats
        )

    def child_callback(query: CallbackQuery) -> bool:
        return (query.data or "").startswith("time:") and query.from_user.id in children

    @router.message(from_stranger_asking)
    async def introduce(message: Message) -> None:
        # The only way to learn a new child's numeric ID; the main router then refuses access.
        logger.info("child_time.unknown_user id=%s", message.chat.id)
        raise SkipHandler()

    @router.message(from_child)
    async def menu(message: Message) -> None:
        try:
            status = await api.status()
        except TimeApiError as exc:
            await message.answer(str(exc))
            return
        await message.answer(render(status), reply_markup=keyboard(status))

    @router.callback_query(child_callback)
    async def press(query: CallbackQuery) -> None:
        message = query.message
        if not isinstance(message, Message) or message.chat.id != query.from_user.id:
            await query.answer("Открой меню командой /time", show_alert=True)
            return
        action = (query.data or "").removeprefix("time:")
        choice = next((amount for amount in AMOUNTS if action == f"add:{amount}"), None)
        # Anything else is a button from an older menu: show the current one instead.
        if busy.locked():
            await query.answer("Подожди, предыдущее нажатие ещё выполняется.")
            return
        async with busy:
            await query.answer("Добавляю…" if choice else "Обновляю…")
            try:
                status = await (api.allocate(choice) if choice else api.status())
            except TimeApiError as exc:
                await message.answer(str(exc))
                return
            try:
                await message.edit_text(render(status), reply_markup=keyboard(status))
            except TelegramBadRequest as exc:
                if "message is not modified" not in exc.message.lower():
                    raise

    return router
