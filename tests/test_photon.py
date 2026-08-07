import asyncio

import grpc

from kiri import config, http
from kiri.transports import photondm
from kiri.transports.photon import client
from kiri.transports.photon.tokens import Tokens
from kiri.transports.photon.v1 import address_types_pb2 as at
from kiri.transports.photon.v1 import message_types_pb2 as mt

_WHEN = [{"label": "monday", "description": "start of the week"}, {"label": "tuesday"}]


def _event(text, sender, is_from_me=False, received=True):
    message = mt.Message(
        content=mt.MessageContent(text=text),
        sender=at.SingleServiceAddressInfo(address=sender),
        is_from_me=is_from_me,
    )
    event = mt.MessageChangeEvent(is_from_me=is_from_me)
    if received:
        event.message_received.message.CopyFrom(message)
    return event


class _FakeClient:
    def __init__(self, file_error=None):
        self.sent = []
        self.files = []
        self._file_error = file_error

    async def send_text(self, guid, text):
        self.sent.append((guid, text))
        return "guid-1"

    async def send_file(self, guid, path):
        if self._file_error:
            raise self._file_error
        self.files.append((guid, path))


def _transport(monkeypatch, owner="+15551230000"):
    monkeypatch.setattr(config, "PHOTON_OWNER_HANDLE", owner)
    return photondm.Photon()


def test_chat_guid_is_a_direct_chat():
    assert client.chat_guid("+15551234567") == "any;-;+15551234567"


def test_markdown_markers_strip_to_plain_text():
    assert photondm._unmark("**bold** and _italic_ and ~~gone~~") == "bold and italic and gone"


def test_headers_links_and_quotes_read_as_plain_text():
    text = "## Plan\n> note\nsee [docs](https://x.y)"
    assert photondm._unmark(text) == "Plan\nnote\nsee docs (https://x.y)"


def test_fenced_code_passes_through_verbatim():
    text = "run:\n```python\ndef f(**kwargs):\n    pass\n```\ndone **now**"
    assert photondm._unmark(text) == "run:\ndef f(**kwargs):\n    pass\ndone now"


def test_code_spans_keep_their_contents():
    assert photondm._unmark("call `__init__` with `*args*`") == "call __init__ with *args*"


def test_snake_case_survives_in_prose():
    assert photondm._unmark("the chat_guid and channel_id fields") == (
        "the chat_guid and channel_id fields"
    )


def test_send_strips_markdown(monkeypatch):
    transport = _transport(monkeypatch)
    transport._client = _FakeClient()
    asyncio.run(transport.send(0, "**done** edited `config.py`"))
    assert transport._client.sent == [(transport._guid, "done edited config.py")]


def test_send_file_goes_to_the_owner_chat(monkeypatch):
    transport = _transport(monkeypatch)
    transport._client = _FakeClient()
    assert asyncio.run(transport.send_file(0, "/tmp/chart.png")) is None
    assert transport._client.files == [(transport._guid, "/tmp/chart.png")]


def test_send_file_failure_carries_the_grpc_status(monkeypatch):
    transport = _transport(monkeypatch)
    error = grpc.aio.AioRpcError(
        grpc.StatusCode.RESOURCE_EXHAUSTED, grpc.aio.Metadata(), grpc.aio.Metadata(), "too large"
    )
    transport._client = _FakeClient(file_error=error)
    assert asyncio.run(transport.send_file(0, "/tmp/big.mov")) == (
        "error: photon RESOURCE_EXHAUSTED: too large"
    )


def test_owner_text_becomes_an_inbound(monkeypatch):
    inbound = _transport(monkeypatch)._inbound(_event("hi there", "+15551230000"))
    assert inbound.channel_id == 0
    assert inbound.text == "hi there"


def test_inbound_sender_read_from_the_event_actor(monkeypatch):
    event = mt.MessageChangeEvent(is_from_me=False)
    event.actor.address = "+15551230000"
    event.message_received.message.content.text = "hi via actor"
    inbound = _transport(monkeypatch)._inbound(event)
    assert inbound.text == "hi via actor"


def test_owner_handle_match_is_case_insensitive(monkeypatch):
    inbound = _transport(monkeypatch, "Owner@Example.com")._inbound(
        _event("hi", "owner@example.com")
    )
    assert inbound.text == "hi"


def test_a_stranger_is_ignored(monkeypatch):
    assert _transport(monkeypatch)._inbound(_event("hi", "+19998887777")) is None


def test_our_own_send_is_ignored(monkeypatch):
    assert _transport(monkeypatch)._inbound(_event("hi", "+15551230000", is_from_me=True)) is None


def test_a_non_message_event_is_ignored(monkeypatch):
    assert _transport(monkeypatch)._inbound(_event("", "+15551230000", received=False)) is None


def test_an_empty_message_is_ignored(monkeypatch):
    assert _transport(monkeypatch)._inbound(_event("   ", "+15551230000")) is None


def _reaction(kind, actor, is_from_me=False, emoji=""):
    event = mt.MessageChangeEvent(is_from_me=is_from_me)
    event.actor.address = actor
    event.reaction_added.reaction.kind = kind
    event.reaction_added.reaction.emoji = emoji
    return event


def test_owner_reaction_becomes_a_note(monkeypatch):
    inbound = _transport(monkeypatch)._inbound(
        _reaction(mt.MESSAGE_REACTION_KIND_LOVE, "+15551230000")
    )
    assert "loved" in inbound.text


def test_owner_emoji_reaction_keeps_the_emoji(monkeypatch):
    inbound = _transport(monkeypatch)._inbound(
        _reaction(mt.MESSAGE_REACTION_KIND_EMOJI, "+15551230000", emoji="\U0001f525")
    )
    assert "\U0001f525" in inbound.text


def test_a_stranger_reaction_is_ignored(monkeypatch):
    assert (
        _transport(monkeypatch)._inbound(_reaction(mt.MESSAGE_REACTION_KIND_LIKE, "+19998887777"))
        is None
    )


def test_ask_sends_the_numbered_question_and_maps_the_reply(monkeypatch):
    transport = _transport(monkeypatch)
    transport._client = _FakeClient()

    async def scenario():
        task = asyncio.create_task(transport.ask(0, "when?", _WHEN, False))
        while transport._pending is None:
            await asyncio.sleep(0)
        transport._pending.set_result("2")
        return await task

    answer = asyncio.run(scenario())
    assert answer == "tuesday"
    guid, text = transport._client.sent[0]
    assert "1) monday" in text and "2) tuesday" in text


def test_ask_takes_free_text_over_the_options(monkeypatch):
    transport = _transport(monkeypatch)
    transport._client = _FakeClient()

    async def scenario():
        task = asyncio.create_task(transport.ask(0, "when?", _WHEN, False))
        while transport._pending is None:
            await asyncio.sleep(0)
        transport._pending.set_result("friday")
        return await task

    assert asyncio.run(scenario()) == "friday"


class _Resp:
    def __init__(self, data):
        self._data = data

    def raise_for_status(self):
        pass

    def json(self):
        return {"data": self._data}


def _mock_tokens(monkeypatch, data):
    async def request(method, url, headers=None):
        return _Resp(data)

    monkeypatch.setattr(http, "request", request)
    return Tokens("pid", "secret")


def test_shared_token_uses_the_shared_gateway(monkeypatch):
    tokens = _mock_tokens(monkeypatch, {"type": "shared", "token": "T", "expiresIn": 900})
    assert asyncio.run(tokens.address()) == "imessage.spectrum.photon.codes:443"
    assert asyncio.run(tokens.bearer()) == "T"


def test_a_single_dedicated_line_resolves_to_its_host(monkeypatch):
    tokens = _mock_tokens(
        monkeypatch,
        {"type": "dedicated", "auth": {"line1": "T1"}, "numbers": {"line1": "+1"}, "expiresIn": 900},
    )
    assert asyncio.run(tokens.address()) == "line1.imsg.photon.codes:443"
    assert asyncio.run(tokens.bearer()) == "T1"


def test_multiple_dedicated_lines_fail_loud(monkeypatch):
    tokens = _mock_tokens(
        monkeypatch,
        {"type": "dedicated", "auth": {"a": "1", "b": "2"}, "numbers": {}, "expiresIn": 900},
    )
    try:
        asyncio.run(tokens.address())
        raise AssertionError("expected a RuntimeError")
    except RuntimeError as exc:
        assert "dedicated" in str(exc)
