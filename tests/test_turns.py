import asyncio
import json
import os
from contextlib import asynccontextmanager

import httpx2
import pytest

from kiri import config, db, http, turns
from kiri.engine import llm
from kiri.engine.context import Session
from kiri.engine.providers.base import AuthRequired
from kiri.engine.providers.openai import OpenAI
from kiri.scheduling import events
from kiri.tools.reload import Restart
from kiri.transports.base import Inbound


class _Transport:
    name = "fake"

    def __init__(self):
        self.sent = []

    async def send(self, channel_id, text):
        self.sent.append(text)

    @asynccontextmanager
    async def typing(self, channel_id):
        yield


class _Sessions:
    def __init__(self):
        self.saved = []
        self.dropped = []
        self.notes = []

    def get(self, channel_id):
        return f"session-{channel_id}"

    def save(self, session):
        self.saved.append(session)

    def drop(self, channel_id):
        self.dropped.append(channel_id)

    def note(self, channel_id, text):
        self.notes.append(text)


@pytest.fixture
def rig(monkeypatch):
    transport = _Transport()
    sessions = _Sessions()
    dispatcher = turns.Dispatcher(transport, sessions, store=None, mcp_tools=[])
    return dispatcher, transport, sessions


def _msg(text):
    return Inbound(channel_id=1, text=text)


def test_active_channel_finds_a_running_turn_and_ignores_finished_ones(rig):
    dispatcher, _, _ = rig

    async def _check():
        done = asyncio.create_task(asyncio.sleep(0))
        await done
        running = asyncio.create_task(asyncio.sleep(5))
        dispatcher.tasks = {7: done, 9: running}
        assert dispatcher.active_channel() == 9
        running.cancel()
        dispatcher.tasks = {7: done}
        assert dispatcher.active_channel() is None

    asyncio.run(_check())


def test_a_slow_turn_says_it_is_still_alive(rig, monkeypatch):
    # The owner cannot see the agent loop. A long turn that says nothing is
    # indistinguishable from a hung one.
    dispatcher, transport, _ = rig
    slept = []

    async def instant(delay):
        slept.append(delay)
        if len(slept) > 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", instant)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(dispatcher._slow_note(1, Session(1, "base")))

    assert slept[:2] == [60, 300]
    assert transport.sent == ["still working (1m).", "still working (6m)."]


def test_a_turn_runs_and_the_session_is_saved(rig, monkeypatch):
    dispatcher, transport, sessions = rig
    monkeypatch.setattr(dispatcher, "_turn", lambda s, text, images=None: _reply(f"echo: {text}"))

    asyncio.run(_run(dispatcher, "hello"))
    assert transport.sent == ["echo: hello"]
    assert sessions.saved == ["session-1"]


def test_two_messages_in_one_loop_batch_are_answered_in_order(rig, monkeypatch):
    dispatcher, transport, _ = rig

    async def turn(session, text, images=None):
        return f"reply to {text}"

    monkeypatch.setattr(dispatcher, "_turn", turn)

    async def go():
        first = await dispatcher.on_message(_msg("FIRST"))
        # no await between the two sends: same gateway batch
        await dispatcher.on_message(_msg("SECOND"))
        await first

    asyncio.run(go())
    assert transport.sent == ["reply to FIRST", "reply to SECOND"]


def test_a_message_mid_turn_queues_as_a_follow_up(rig, monkeypatch):
    dispatcher, transport, _ = rig
    started, release = asyncio.Event(), asyncio.Event()

    async def turn(session, text, images=None):
        if text == "first":
            started.set()
            await release.wait()
        return f"done: {text}"

    monkeypatch.setattr(dispatcher, "_turn", turn)

    async def go():
        task = await dispatcher.on_message(_msg("first"))
        await started.wait()
        assert await dispatcher.on_message(_msg("second")) is None
        release.set()
        await task

    asyncio.run(go())
    assert transport.sent == ["done: first", "done: second"]


def test_a_message_aborts_the_post_and_steers_the_same_turn(rig, monkeypatch):
    dispatcher, transport, sessions = rig
    session = Session(1, "base")
    monkeypatch.setattr(sessions, "get", lambda channel: session)
    monkeypatch.setattr(config, "OPENAI_API_KEY", "test")
    monkeypatch.setattr(llm, "_chat", OpenAI())
    monkeypatch.setattr(llm, "_sink", None)
    started, aborted = asyncio.Event(), asyncio.Event()
    requests = []

    async def post(request):
        requests.append(json.loads(request.content)["messages"])
        if len(requests) == 1:
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                aborted.set()
                raise
        assert aborted.is_set()
        return httpx2.Response(200, json={"choices": [{"message": {"content": "steered reply"}}]})

    async def go():
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(post)) as client:
            monkeypatch.setattr(http, "client", lambda: client)
            task = await dispatcher.on_message(_msg("original"))
            await asyncio.wait_for(started.wait(), 1)
            assert await dispatcher.on_message(_msg("first change")) is None
            assert await dispatcher.on_message(_msg("second change")) is None
            await asyncio.wait_for(task, 1)

    asyncio.run(go())
    first, second = requests
    assert [message["role"] for message in second] == ["system", "user"]
    assert second[-1]["content"] == first[-1]["content"] + "\n\nfirst change\n\nsecond change"
    assert [message["role"] for message in session.messages] == ["user", "assistant"]
    assert transport.sent == ["steered reply"]
    assert sessions.dropped == []


def test_a_queued_skill_and_the_message_after_it_do_not_abort_the_query(rig, monkeypatch):
    dispatcher, transport, sessions = rig
    session = Session(1, "base")
    monkeypatch.setattr(sessions, "get", lambda channel: session)
    monkeypatch.setattr(turns.catalog, "load", lambda name: "Check the weather.")
    started, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def complete(system, messages, schemas):
        requests.append(messages[-1]["content"])
        if len(requests) == 1:
            started.set()
            await release.wait()
        return {"content": [{"type": "text", "text": "done"}]}

    monkeypatch.setattr(llm, "complete", complete)

    async def go():
        task = await dispatcher.on_message(_msg("original"))
        await asyncio.wait_for(started.wait(), 1)
        await dispatcher.on_message(_msg("/weather"))
        await dispatcher.on_message(_msg("after the skill"))
        release.set()
        await asyncio.wait_for(task, 1)

    asyncio.run(go())
    assert len(requests) == 3
    assert requests[0].startswith("original\n\n")
    assert requests[1].startswith("The owner invoked the /weather skill.")
    assert requests[2] == [{"type": "text", "text": "after the skill"}]
    assert transport.sent == ["done", "done", "done"]


@pytest.mark.parametrize("command", ["stop", "/stop", "cancel", None])
def test_stop_or_shutdown_wins_over_a_pending_steer(rig, monkeypatch, command):
    dispatcher, transport, sessions = rig
    session = Session(1, "base")
    monkeypatch.setattr(sessions, "get", lambda channel: session)
    started, cancelled = asyncio.Event(), asyncio.Event()
    calls = []

    async def complete(system, messages, schemas):
        calls.append(messages[-1]["content"])
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    monkeypatch.setattr(llm, "complete", complete)

    async def go():
        task = await dispatcher.on_message(_msg("original"))
        await asyncio.wait_for(started.wait(), 1)
        await dispatcher.on_message(_msg("change"))
        if command:
            await dispatcher.on_message(_msg(command))
            await asyncio.wait_for(task, 1)
        else:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)

    asyncio.run(go())
    assert cancelled.is_set()
    assert len(calls) == 1
    assert sessions.dropped == [1]
    assert transport.sent == (["stopped."] if command else [])


def test_mid_turn_messages_drain_as_one_nudge(rig):
    dispatcher, _, _ = rig
    dispatcher.pending[1] = [_msg("first extra"), _msg("second extra")]

    text, images = asyncio.run(dispatcher._drain_nudges(1))
    assert text == "first extra\n\nsecond extra"
    assert images is None
    assert dispatcher.pending[1] == []


def test_a_voice_nudge_is_transcribed(rig, monkeypatch):
    dispatcher, _, _ = rig

    async def transcribe(audio):
        return "spoken words"

    monkeypatch.setattr(turns.stt, "transcribe", transcribe)
    dispatcher.pending[1] = [Inbound(channel_id=1, text="", audio=b"raw")]

    text, _ = asyncio.run(dispatcher._drain_nudges(1))
    assert text == "spoken words"


def test_a_reply_carries_the_quoted_message_ahead_of_the_text(rig, monkeypatch):
    dispatcher, transport, _ = rig
    monkeypatch.setattr(dispatcher, "_turn", lambda s, text, images=None: _reply(text))
    inbound = Inbound(channel_id=1, text="which ones?", quote="In reply to your message:\n> 3 PRs")

    async def _go():
        await (await dispatcher.on_message(inbound))

    asyncio.run(_go())
    assert transport.sent == ["In reply to your message:\n> 3 PRs\n\nwhich ones?"]


def test_a_voice_reply_keeps_its_quote(rig, monkeypatch):
    dispatcher, _, _ = rig

    async def transcribe(audio):
        return "spoken words"

    monkeypatch.setattr(turns.stt, "transcribe", transcribe)
    dispatcher.pending[1] = [
        Inbound(channel_id=1, text="", audio=b"raw", quote="In reply to your message:\n> hi")
    ]

    text, _ = asyncio.run(dispatcher._drain_nudges(1))
    assert text == "In reply to your message:\n> hi\n\nspoken words"


def test_stop_clears_the_queue_and_cancels_the_running_turn(rig, monkeypatch):
    dispatcher, transport, sessions = rig
    started = asyncio.Event()

    async def turn(session, text, images=None):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(dispatcher, "_turn", turn)

    async def go():
        task = await dispatcher.on_message(_msg("long one"))
        await started.wait()
        await dispatcher.on_message(_msg("queued"))
        await dispatcher.on_message(_msg("stop"))
        await task

    asyncio.run(go())
    assert transport.sent == ["stopped."]
    assert sessions.dropped == [1]
    assert sessions.saved == []


def test_stop_with_nothing_running_says_so(rig):
    asyncio.run(_stop(rig[0]))
    assert rig[1].sent == ["nothing running."]


def test_slash_stop_stops_the_running_turn_like_stop(rig, monkeypatch):
    dispatcher, transport, _ = rig
    started = asyncio.Event()

    async def turn(session, text, images=None):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(dispatcher, "_turn", turn)

    async def go():
        task = await dispatcher.on_message(_msg("long one"))
        await started.wait()
        await dispatcher.on_message(_msg("/stop"))
        await task

    asyncio.run(go())
    assert transport.sent == ["stopped."]


def test_stop_with_only_background_runs_cancels_them_and_notes_it(rig):
    dispatcher, transport, sessions = rig

    async def go():
        job = asyncio.create_task(asyncio.sleep(3600))
        dispatcher.background[job] = db.Run.create(channel_id=1, instruction="crawl every changelog")
        await _stop(dispatcher)
        with pytest.raises(asyncio.CancelledError):
            await job

    asyncio.run(go())
    assert transport.sent == ["stopped in the background:\n- crawl every changelog"]
    assert dispatcher.background == {}
    assert list(db.Run.select()) == []
    assert sessions.notes == ["The owner stopped this background run before it finished:\n\ncrawl every changelog"]


def test_stop_mid_turn_leaves_background_runs_and_says_how_to_end_them(rig, monkeypatch):
    dispatcher, transport, _ = rig
    started = asyncio.Event()

    async def turn(session, text, images=None):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(dispatcher, "_turn", turn)

    async def go():
        job = asyncio.create_task(asyncio.sleep(3600))
        dispatcher.background[job] = db.Run.create(channel_id=1, instruction="crawl")
        task = await dispatcher.on_message(_msg("long one"))
        await started.wait()
        await _stop(dispatcher)
        await task
        assert not job.cancelled()
        job.cancel()

    asyncio.run(go())
    assert transport.sent == ["stopped. Background runs are still going; send stop again to end them."]


def test_bg_sent_mid_turn_starts_now_instead_of_folding_into_the_turn(rig, monkeypatch):
    dispatcher, transport, _ = rig
    os.makedirs(config.EVENTS_DIR)
    started, release = asyncio.Event(), asyncio.Event()

    async def turn(session, text, images=None):
        started.set()
        await release.wait()
        return "done"

    monkeypatch.setattr(dispatcher, "_turn", turn)

    async def go():
        task = await dispatcher.on_message(_msg("long one"))
        await started.wait()
        await dispatcher.on_message(_msg("/bg summarize the downloads folder"))
        assert dispatcher.pending[1] == []
        release.set()
        await task

    asyncio.run(go())
    assert transport.sent == ["started in the background.", "done"]
    [(_, body)] = events.take()
    assert body == "summarize the downloads folder"


def test_a_command_sent_mid_turn_keeps_its_place_and_is_not_folded_in(rig):
    dispatcher, _, _ = rig
    dispatcher.pending[1] = [_msg("also check logs"), _msg("/new"), _msg("hello again")]

    text, _ = asyncio.run(dispatcher._drain_nudges(1))

    assert text == "also check logs"
    assert [inbound.text for inbound in dispatcher.pending[1]] == ["/new", "hello again"]


def test_the_heartbeat_names_the_tool_call_in_flight(rig, monkeypatch):
    dispatcher, transport, _ = rig
    session = Session(1, "base")
    session.running = [{"name": "shell", "input": {"command": "rsync -a ~/photos\n  /mnt/backup", "timeout": 900}}]
    slept = []

    async def instant(delay):
        slept.append(delay)
        if len(slept) > 1:
            raise asyncio.CancelledError

    monkeypatch.setattr(asyncio, "sleep", instant)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(dispatcher._slow_note(1, session))

    assert transport.sent == ["still working (1m), running shell `rsync -a ~/photos /mnt/backup`."]


def test_shutdown_cancellation_is_not_swallowed(rig, monkeypatch):
    dispatcher, _, sessions = rig
    started = asyncio.Event()

    async def turn(session, text, images=None):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(dispatcher, "_turn", turn)

    async def go():
        task = await dispatcher.on_message(_msg("long one"))
        await started.wait()
        # shutdown-style cancel, not the owner's `stop`
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert sessions.dropped == [1]
    assert sessions.saved == []


def test_an_error_rolls_the_session_back(rig, monkeypatch):
    dispatcher, transport, sessions = rig

    async def boom(session, text, images=None):
        raise RuntimeError("exa exploded")

    monkeypatch.setattr(dispatcher, "_turn", boom)

    asyncio.run(_run(dispatcher, "search"))
    assert transport.sent == ["error: exa exploded\nsend /retry to pick up from the last checkpoint."]
    assert sessions.dropped == [1]
    assert sessions.saved == []


def test_expired_auth_logs_in_then_resumes_the_turn(rig, monkeypatch):
    dispatcher, transport, sessions = rig

    class _Provider:
        name = "xai"

    attempts = []

    async def turn(session, text, images=None):
        attempts.append(text)
        if len(attempts) == 1:
            raise AuthRequired(_Provider(), "expired")
        return "done"

    async def reauth(channel, provider):
        await transport.send(channel, f"{provider.name} login needed")

    monkeypatch.setattr(dispatcher, "_turn", turn)
    monkeypatch.setattr(dispatcher, "reauth", reauth)

    asyncio.run(_run(dispatcher, "what's on my calendar"))
    # Second call resumes with no text, keeping the session it built the first time.
    assert attempts == ["what's on my calendar", None]
    assert transport.sent == ["xai login needed", "done"]
    assert sessions.dropped == []
    assert sessions.saved == ["session-1"]


def test_reload_saves_the_turn_and_marks_a_resume(rig, monkeypatch):
    dispatcher, transport, sessions = rig
    restarted, marks = [], []

    async def turn(session, text, images=None):
        raise Restart()

    monkeypatch.setattr(dispatcher, "_turn", turn)
    monkeypatch.setattr(turns.reload, "restart", lambda: restarted.append(True))
    monkeypatch.setattr(turns.resume, "mark", marks.append)

    asyncio.run(_run(dispatcher, "reload yourself"))
    assert transport.sent == []
    assert sessions.saved == ["session-1"]
    assert sessions.dropped == []
    assert marks == [1]
    assert restarted == [True]


def test_a_slash_invocation_force_loads_the_skill_body(monkeypatch):
    monkeypatch.setattr(turns.catalog, "load", lambda name: "Run curl wttr.in." if name == "wttr" else None)

    message, err = turns._expand_skill("/wttr london")

    assert err is None
    assert "Run curl wttr.in." in message
    assert "Their message: london" in message


def test_an_unknown_slash_skill_fails_loud_with_the_available_names(monkeypatch):
    monkeypatch.setattr(turns.catalog, "load", lambda name: None)
    monkeypatch.setattr(turns.catalog, "names", lambda: ["wttr"])

    message, err = turns._expand_skill("/nope")

    assert message == "/nope"
    assert err == "no skill 'nope'. have: wttr."


def test_plain_text_passes_through_untouched(monkeypatch):
    message, err = turns._expand_skill("what's the weather?")

    assert message == "what's the weather?"
    assert err is None


async def _reply(text):
    return text


async def _run(dispatcher, text):
    await (await dispatcher.on_message(_msg(text)))


async def _stop(dispatcher):
    await dispatcher.on_message(_msg("stop"))
