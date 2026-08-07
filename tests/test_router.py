import asyncio
from contextlib import asynccontextmanager

import pytest

from kiri.transports import registry
from kiri.transports.router import Router


class _Child:
    def __init__(self, name):
        self.name = name
        self.style = f"{name} style"
        self.sent = []
        self.files = []
        self.asked = []
        self.typed = []
        self.notified = []
        self.ran = None
        self.commands = None

    async def run(self, on_message, commands):
        self.ran = on_message
        self.commands = commands

    async def ready(self):
        pass

    async def owner_channel(self):
        return f"{self.name} owner"

    async def send(self, channel_id, text):
        self.sent.append((channel_id, text))

    async def send_file(self, channel_id, path):
        self.files.append((channel_id, path))

    async def ask(self, channel_id, question, options, multi_select):
        self.asked.append(channel_id)
        return "answer"

    @asynccontextmanager
    async def typing(self, channel_id):
        self.typed.append(channel_id)
        yield

    async def notify_owner(self, text):
        self.notified.append(text)


def _router():
    discord, point = _Child("discord"), _Child("photon")
    return Router(discord, point), discord, point


def test_channel_zero_routes_to_the_point_transport():
    router, discord, point = _router()
    asyncio.run(router.send(0, "hi"))
    assert point.sent == [(0, "hi")]
    assert discord.sent == []


def test_other_channels_route_to_discord():
    router, discord, point = _router()
    asyncio.run(router.send(123456789, "hi"))
    assert discord.sent == [(123456789, "hi")]
    assert point.sent == []


def test_ask_routes_by_channel():
    router, discord, point = _router()
    assert asyncio.run(router.ask(0, "q", [], False)) == "answer"
    assert point.asked == [0]
    assert discord.asked == []


def test_typing_routes_by_channel():
    router, discord, point = _router()

    async def scenario():
        async with router.typing(42):
            pass

    asyncio.run(scenario())
    assert discord.typed == [42]
    assert point.typed == []


def test_notify_owner_reaches_both_surfaces():
    router, discord, point = _router()
    asyncio.run(router.notify_owner("note"))
    assert discord.notified == ["note"]
    assert point.notified == ["note"]


def test_run_starts_both_children_on_the_same_handler():
    router, discord, point = _router()
    commands = [("stop", "Stop.", None)]

    async def handler(inbound):
        pass

    asyncio.run(router.run(handler, commands))
    assert discord.ran is handler
    assert point.ran is handler
    assert discord.commands is commands
    assert point.commands is commands


def test_send_file_routes_by_channel():
    router, discord, point = _router()
    asyncio.run(router.send_file(0, "/tmp/a.png"))
    asyncio.run(router.send_file(42, "/tmp/b.png"))
    assert point.files == [(0, "/tmp/a.png")]
    assert discord.files == [(42, "/tmp/b.png")]


def test_owner_channel_and_style_come_from_discord():
    router, discord, point = _router()
    assert asyncio.run(router.owner_channel()) == "discord owner"
    assert router.style == "discord style"
    assert router.name == "discord,photon"


def test_build_a_pair_returns_a_router():
    assert isinstance(registry.build("discord,photon"), Router)
    assert isinstance(registry.build("photon, discord"), Router)


def test_build_a_single_name_returns_the_transport():
    assert type(registry.build("photon")).name == "photon"


def test_build_rejects_a_pair_without_discord():
    with pytest.raises(SystemExit):
        registry.build("photon,terminal")


def test_build_rejects_more_than_two():
    with pytest.raises(SystemExit):
        registry.build("discord,photon,terminal")


def test_build_rejects_an_unknown_name_in_a_pair():
    with pytest.raises(SystemExit):
        registry.build("discord,smoke-signals")
