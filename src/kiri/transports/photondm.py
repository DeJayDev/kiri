import asyncio
import re
import sys
from contextlib import asynccontextmanager

import grpc
import httpx2

from kiri import config
from kiri.transports.base import Inbound, Transport, pick
from kiri.transports.photon import client as photon
from kiri.transports.photon.tokens import Tokens
from kiri.transports.photon.v1 import message_types_pb2 as mt

# One owner, one DM -- the channel id is a constant, as in the terminal transport.
# iMessage chats are string GUIDs, which don't fit Inbound.channel_id (an int),
# and Kiri only ever talks to its owner, so there is nothing to route.
_CHANNEL = 0

_REACTION_VERBS = {
    mt.MESSAGE_REACTION_KIND_LOVE: "loved",
    mt.MESSAGE_REACTION_KIND_LIKE: "liked",
    mt.MESSAGE_REACTION_KIND_DISLIKE: "disliked",
    mt.MESSAGE_REACTION_KIND_LAUGH: "laughed at",
    mt.MESSAGE_REACTION_KIND_EMPHASIZE: "emphasized",
    mt.MESSAGE_REACTION_KIND_QUESTION: "questioned",
}

_CODE_SPAN = re.compile(r"`([^`]+)`")
# Ordered: bold strips before italic, or `**x**` leaves stray asterisks behind.
_MARKERS = [
    (re.compile(r"^#{1,6}\s+"), ""),
    (re.compile(r"^>\s?"), ""),
    (re.compile(r"!?\[([^\]]*)\]\(([^)]+)\)"), r"\1 (\2)"),
    (re.compile(r"\*\*([^*]+)\*\*"), r"\1"),
    (re.compile(r"__([^_]+)__"), r"\1"),
    (re.compile(r"\*([^*\s][^*]*)\*"), r"\1"),
    (re.compile(r"(?<!\w)_([^_]+)_(?!\w)"), r"\1"),
    (re.compile(r"~~([^~]+)~~"), r"\1"),
]


def _unmark(text):
    # iMessage renders no markdown; strip the markers Kiri habitually emits into
    # readable plain text. Fenced blocks and code spans pass through verbatim --
    # `**kwargs` and `__init__` are content, not styling.
    lines = []
    in_fence = False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            continue
        lines.append(line if in_fence else _unmark_line(line))
    return "\n".join(lines)


def _unmark_line(line):
    spans = []

    def stash(match):
        spans.append(match.group(1))
        return f"\x00{len(spans) - 1}\x00"

    line = _CODE_SPAN.sub(stash, line)
    for pattern, replacement in _MARKERS:
        line = pattern.sub(replacement, line)
    return re.sub(r"\x00(\d+)\x00", lambda match: spans[int(match.group(1))], line)


class Photon(Transport):
    name = "photon"
    style = "You are talking over iMessage, which renders no markdown, so write plain text."

    def __init__(self):
        self._tokens = Tokens(config.PHOTON_PROJECT_ID, config.PHOTON_PROJECT_SECRET)
        self._guid = photon.chat_guid(config.PHOTON_OWNER_HANDLE)
        self._client = None
        self._ready = asyncio.Event()
        # Set while ask() waits; the receive loop hands it the owner's next reply
        # instead of starting a new turn.
        self._pending = None
        # Highest durable event sequence seen. Feeds CatchUpEvents on reconnect for
        # gap-free replay. In-memory only: a full process restart replays nothing
        # (see run()'s reconnect note).
        self._sequence = None

    @classmethod
    def missing(cls):
        gaps = []
        if not config.PHOTON_PROJECT_ID:
            gaps.append("photon spectrum_project_id")
        if not config.PHOTON_PROJECT_SECRET:
            gaps.append("photon spectrum_project_secret")
        if not config.PHOTON_OWNER_HANDLE:
            gaps.append("photon owner_handle")
        return ", ".join(gaps) or None

    async def run(self, on_message, commands):
        while True:
            client = photon.Client(self._tokens)
            try:
                await client.connect()
                self._client = client
                self._ready.set()
                await self._replay(client, on_message)
                async for sequence, event in client.subscribe():
                    if sequence is not None:
                        self._sequence = sequence
                    await self._deliver(event, on_message)
            except asyncio.CancelledError:
                await client.close()
                raise
            except (grpc.aio.AioRpcError, httpx2.TransportError) as exc:
                # Stream drop or a passing network outage. Reconnect; CatchUpEvents
                # replays anything sent during the blip. A bad token instead surfaces
                # as an HTTPStatusError, which is left uncaught to crash loud.
                # ponytail: _sequence is in-memory, so a full restart (not a
                # reconnect) still misses messages sent while down -- persist it if
                # that bites.
                print(f"photon: connection lost ({exc!r}), reconnecting", file=sys.stderr)
            finally:
                self._ready.clear()
            await client.close()
            await asyncio.sleep(2)

    async def _replay(self, client, on_message):
        if self._sequence is None:
            return
        try:
            async for sequence, event in client.catch_up(self._sequence):
                if sequence is not None:
                    self._sequence = sequence
                await self._deliver(event, on_message)
        except grpc.aio.AioRpcError as exc:
            if exc.code() != grpc.StatusCode.INVALID_ARGUMENT:
                raise
            # The server evicted this cursor and told us to restart from empty;
            # drop it and join the live stream instead of looping on a dead cursor.
            self._sequence = None

    async def _deliver(self, event, on_message):
        inbound = self._inbound(event)
        if inbound is None:
            return
        if self._pending is not None and not self._pending.done():
            self._pending.set_result(inbound.text)
            return
        await on_message(inbound)

    def _inbound(self, event):
        # Only the owner's own inbound starts a turn: skip our own sends and anyone
        # who isn't the owner. Text messages carry their body; a tapback on one of
        # our messages arrives as a reaction event we surface as a note.
        if event.is_from_me:
            return None
        if event.HasField("message_received"):
            message = event.message_received.message
            # The triggering participant rides on the event's actor; message.sender
            # is a fallback for shapes that populate it instead.
            if not self._from_owner(event.actor.address or message.sender.address):
                return None
            text = message.content.text.strip()
            return Inbound(channel_id=_CHANNEL, text=text) if text else None
        if event.HasField("reaction_added"):
            if not self._from_owner(event.actor.address):
                return None
            verb = self._verb(event.reaction_added.reaction)
            return Inbound(channel_id=_CHANNEL, text=f"[the owner {verb} one of your messages]")
        return None

    def _from_owner(self, address):
        return address.lower() == config.PHOTON_OWNER_HANDLE.lower()

    def _verb(self, reaction):
        if reaction.kind == mt.MESSAGE_REACTION_KIND_EMOJI and reaction.emoji:
            return f"reacted {reaction.emoji} to"
        return _REACTION_VERBS.get(reaction.kind, "reacted to")

    async def ready(self):
        await self._ready.wait()

    async def _say(self, text):
        await self._client.send_text(self._guid, _unmark(text))

    async def owner_channel(self):
        return _CHANNEL

    async def send(self, channel_id, text):
        await self._say(text or "(no output)")

    async def send_file(self, channel_id, path):
        try:
            await self._client.send_file(self._guid, path)
        except grpc.aio.AioRpcError as exc:
            return f"error: photon {exc.code().name}: {exc.details()}"
        return None

    async def ask(self, channel_id, question, options, multi_select):
        lines = [question]
        for index, option in enumerate(options, 1):
            description = option.get("description")
            suffix = f" -- {description}" if description else ""
            lines.append(f"  {index}) {option['label']}{suffix}")
        lines.append("reply by number, or type your own answer.")

        # Open the pending future before sending: a reply landing during the send's
        # round-trip would otherwise be dispatched as a new turn, not the answer.
        self._pending = asyncio.get_running_loop().create_future()
        try:
            await self._say("\n".join(lines))
            # No answer within the hour and the tool reports the timeout rather than
            # holding the turn open forever.
            answer = await asyncio.wait_for(self._pending, timeout=3600)
        except asyncio.TimeoutError:
            return "error: the owner did not answer within an hour"
        finally:
            self._pending = None
        return pick(answer, options, multi_select) or answer

    @asynccontextmanager
    async def typing(self, channel_id):
        # Best-effort: a failed typing write must not sink the turn it wraps.
        try:
            await self._client.set_typing(self._guid, True)
        except grpc.aio.AioRpcError:
            pass
        try:
            yield
        finally:
            try:
                await self._client.set_typing(self._guid, False)
            except grpc.aio.AioRpcError:
                pass

    async def notify_owner(self, text):
        await self._say(text)
