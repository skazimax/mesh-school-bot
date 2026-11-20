import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from aiogram import Bot, Dispatcher, Router
from aiogram.types import BotCommand, CallbackQuery, Chat, Message, Update, User

from app.bot import child_time

CHILD, PARENT, STRANGER = 5, 7, 9
STATUS = {
    "name": "Ребёнок",
    "balance": 40,
    "blocks": [],
    "blocked_until": None,
    "phone": {"available": True, "allocated": 15, "remaining": 8, "closed": None},
}


def status(**changes):
    return {**STATUS, **changes}


def message(user, text="привет"):
    return Message(
        message_id=1,
        date=dt.datetime.now(dt.UTC),
        chat=Chat(id=user, type="private"),
        from_user=User(id=user, is_bot=False, first_name="x"),
        text=text,
    )


def press(user, data):
    return CallbackQuery(
        id="1",
        from_user=User(id=user, is_bot=False, first_name="x"),
        chat_instance="c",
        data=data,
        message=message(user),
    )


class Harness:
    def __init__(self, api):
        self.api = api
        self.main_seen = []
        main = Router()
        main.message()(self._main_message)
        main.callback_query()(self._main_callback)
        self.dispatcher = Dispatcher()
        self.dispatcher.include_router(
            child_time.build_router(
                SimpleNamespace(child_chats=frozenset({CHILD}), allowed_chats=frozenset({PARENT})),
                api,
            )
        )
        self.dispatcher.include_router(main)

    async def _main_message(self, event):
        self.main_seen.append(event)

    async def _main_callback(self, event):
        self.main_seen.append(event)

    def feed(self, **update):
        bot = Bot("1:a")
        asyncio.run(self.dispatcher.feed_update(bot, Update(update_id=1, **update)))


def fake_api(**overrides):
    return SimpleNamespace(
        status=AsyncMock(return_value=status()),
        allocate=AsyncMock(return_value=status(balance=25)),
        **overrides,
    )


def test_child_time_command_gets_the_menu():
    harness = Harness(fake_api())
    with patch.object(Message, "answer", AsyncMock()) as answer:
        harness.feed(message=message(CHILD, "/time"))
    assert harness.main_seen == []
    assert "В кошельке: 40" in answer.call_args.args[0]


def test_child_keeps_the_usual_commands():
    harness = Harness(fake_api())
    with patch.object(Message, "answer", AsyncMock()) as answer:
        harness.feed(message=message(CHILD, "/week"))
        harness.feed(message=message(CHILD, "/tomorrow"))
    assert len(harness.main_seen) == 2
    answer.assert_not_called()
    harness.api.status.assert_not_called()


def test_child_menu_adds_time_and_hides_channel_setup():
    bot = SimpleNamespace(set_my_commands=AsyncMock())
    base = [BotCommand(command="week", description="w"), BotCommand(command="channel", description="c")]
    asyncio.run(child_time.set_commands(bot, frozenset({CHILD}), base))
    commands = bot.set_my_commands.call_args.args[0]
    assert [c.command for c in commands] == ["time", "week"]


def test_parent_and_stranger_go_to_the_main_handlers():
    harness = Harness(fake_api())
    with patch.object(Message, "answer", AsyncMock()) as answer:
        harness.feed(message=message(PARENT))
        harness.feed(message=message(STRANGER))
    assert len(harness.main_seen) == 2
    answer.assert_not_called()
    harness.api.status.assert_not_called()


def test_stranger_asking_for_time_is_logged_and_passed_on(caplog):
    harness = Harness(fake_api())
    with caplog.at_level("INFO"):
        harness.feed(message=message(STRANGER, "/time"))
    assert f"id={STRANGER}" in caplog.text
    assert len(harness.main_seen) == 1
    harness.api.status.assert_not_called()


def test_child_can_add_only_the_offered_amounts():
    harness = Harness(fake_api())
    with (
        patch.object(CallbackQuery, "answer", AsyncMock()),
        patch.object(Message, "edit_text", AsyncMock()),
    ):
        harness.feed(callback_query=press(CHILD, "time:add:30"))
        harness.feed(callback_query=press(CHILD, "time:add:9999"))
    harness.api.allocate.assert_awaited_once_with(30)


def test_a_button_from_an_older_menu_only_refreshes_it():
    harness = Harness(fake_api())
    with (
        patch.object(CallbackQuery, "answer", AsyncMock()),
        patch.object(Message, "edit_text", AsyncMock()) as edit,
    ):
        harness.feed(callback_query=press(CHILD, "time:add:phone:30"))
    harness.api.allocate.assert_not_called()
    edit.assert_awaited_once()


def test_other_users_cannot_press_time_buttons():
    harness = Harness(fake_api())
    harness.feed(callback_query=press(STRANGER, "time:add:30"))
    harness.api.allocate.assert_not_called()
    assert len(harness.main_seen) == 1


def test_refusal_is_shown_to_the_child():
    api = fake_api()
    api.allocate = AsyncMock(side_effect=child_time.TimeApiError("В кошельке только 5 мин"))
    harness = Harness(api)
    with (
        patch.object(CallbackQuery, "answer", AsyncMock()),
        patch.object(Message, "answer", AsyncMock()) as answer,
    ):
        harness.feed(callback_query=press(CHILD, "time:add:15"))
    assert answer.call_args.args[0] == "В кошельке только 5 мин"


def buttons(state):
    return [b.text for row in child_time.keyboard(state).inline_keyboard for b in row]


def test_keyboard_offers_only_what_can_be_spent():
    assert buttons(status()) == ["+10 мин", "+15 мин", "+30 мин", "🔄 Обновить"]
    assert buttons(status(balance=-10)) == ["🔄 Обновить"]
    assert buttons(status(blocks=[{"subject": "Математика"}])) == ["🔄 Обновить"]
    closed = {**STATUS["phone"], "closed": {"title": "сон", "until": "08:00"}}
    assert buttons(status(phone=closed)) == ["🔄 Обновить"]


def test_keyboard_hides_amounts_that_cannot_be_used_before_the_window():
    soon = {**STATUS["phone"], "closing": {"in": 20, "title": "сон"}}
    assert buttons(status(phone=soon)) == ["+10 мин", "+15 мин", "🔄 Обновить"]
    too_late = {**STATUS["phone"], "closing": {"in": 5, "title": "сон"}}
    assert buttons(status(phone=too_late)) == ["🔄 Обновить"]
    assert "Через 5 мин начнётся сон" in child_time.render(status(phone=too_late))


def test_one_row_of_buttons_serves_both_devices():
    game = {"available": True, "allocated": 15, "remaining": 10}
    assert buttons(status(moonlight=game)) == ["+10 мин", "+15 мин", "+30 мин", "🔄 Обновить"]


def test_buttons_stay_while_only_one_device_is_reachable():
    down = {**STATUS["phone"], "available": False}
    game = {"available": True, "allocated": 0, "remaining": 0}
    assert buttons(status(phone=down, moonlight=game)) == ["+10 мин", "+15 мин", "+30 мин", "🔄 Обновить"]
    assert buttons(status(phone=down)) == ["🔄 Обновить"]


def test_render_warns_when_the_phone_gets_its_minutes_later():
    late = {**STATUS["phone"], "pending": True}
    text = child_time.render(status(phone=late))
    assert "появится чуть позже" in text and "осталось примерно" not in text


def test_a_pause_is_shown_and_hides_the_buttons():
    paused = status(paused_until="2026-11-20T21:30+03:00")
    assert "паузу до 21:30" in child_time.render(paused)
    assert buttons(paused) == ["🔄 Обновить"]


def test_parents_get_the_mini_app_menu_button():
    bot = SimpleNamespace(set_chat_menu_button=AsyncMock())
    asyncio.run(child_time.set_parent_menu(bot, frozenset({PARENT}), "https://time.example/m/s/"))
    call = bot.set_chat_menu_button.call_args.kwargs
    assert call["chat_id"] == PARENT
    assert call["menu_button"].web_app.url == "https://time.example/m/s/"


def test_render_shows_the_tablet():
    tablet = {"available": True, "remaining": 12}
    assert "Планшет: осталось примерно 12" in child_time.render(status(tablet=tablet))
    assert "Планшет" not in child_time.render(status())


def test_render_says_the_time_is_shared():
    game = {"available": True, "allocated": 15, "remaining": 10}
    shared = {"allocated": 15, "remaining": 10}
    text = child_time.render(status(moonlight=game, shared=shared))
    assert "Игры: осталось 10" in text and "Время общее" in text
    assert "Время общее" not in child_time.render(status(moonlight=game))


def test_render_shows_block_and_closed_window():
    closed = {**STATUS["phone"], "closed": {"title": "сон", "until": "08:00"}}
    text = child_time.render(
        status(
            phone=closed,
            blocks=[{"subject": "Математика"}],
            blocked_until="2026-11-16",
        )
    )
    assert "сон, до 08:00" in text
    assert "Блок до 2026-11-16: двойка (Математика)" in text


def api_with(handler):
    return child_time.TimeApi("http://home:8091/", "secret", httpx.MockTransport(handler))


def test_api_sends_the_token_and_returns_data():
    def handler(request):
        assert request.headers["Authorization"] == "Bearer secret"
        assert str(request.url) == "http://home:8091/api/child/status"
        return httpx.Response(200, json=STATUS)

    assert asyncio.run(api_with(handler).status())["balance"] == 40


def test_api_shows_refusals_and_hides_other_errors():
    refused = api_with(lambda r: httpx.Response(409, json={"error": "Нельзя"}))
    broken = api_with(lambda r: httpx.Response(500, json={"error": "internal details"}))

    def offline(request):
        raise httpx.ConnectError("down")

    for api, expected in (
        (refused, "Нельзя"),
        (broken, child_time.UNAVAILABLE),
        (api_with(offline), child_time.UNAVAILABLE),
    ):
        try:
            asyncio.run(api.allocate(15))
        except child_time.TimeApiError as exc:
            assert str(exc) == expected
        else:
            raise AssertionError("expected TimeApiError")
