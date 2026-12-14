import asyncio

from kiri.engine import llm
from kiri.tools.reload import Restart


class Steering:
    def __init__(self):
        self.pending = False
        self.completion = None

    def nudge(self):
        if self.pending:
            return
        self.pending = True
        if self.completion is not None:
            self.completion.cancel()


def _fail_on_early_stop(data):
    # Without this a reply cut off at the output cap reaches the owner looking
    # complete, and a refusal arrives as "(no output)".
    reason = data.get("stop_reason")
    if reason == "max_tokens":
        raise RuntimeError("the reply hit the model's output limit and was cut off")
    if reason == "refusal":
        raise RuntimeError(f"the model refused to answer: {data.get('stop_details') or 'no reason given'}")


async def run(session, user_text, registry, notify, images=None, nudges=None, persist=None, steering=None):
    if user_text is None:
        session.seal_dangling_tools()
    else:
        session.append_user(user_text, images)

    async def take_nudges():
        if steering:
            steering.pending = False
        if not nudges:
            return "", None
        return await nudges()

    while True:
        # Before every request, so both tool loops and pure chat stay bounded.
        await session.maybe_compact()
        while steering and steering.pending:
            text, imgs = await take_nudges()
            session.append_nudge(text, imgs)
        # Checkpoint here and only here: the session always ends on a clean
        # boundary at loop top (never a half-emitted tool call), so a crash or a
        # process cutover mid-turn resumes from the last request instead of losing
        # the whole turn back to its last completed one.
        if persist:
            await persist()
        if steering and steering.pending:
            continue
        completion = llm.complete(session.system(), session.messages, registry.schemas())
        if steering:
            steering.completion = asyncio.create_task(completion)
            try:
                data = await steering.completion
            except asyncio.CancelledError:
                if not steering.pending or asyncio.current_task().cancelling():
                    raise
                continue
            finally:
                steering.completion = None
        else:
            data = await completion
        _fail_on_early_stop(data)
        session.record_usage(data.get("usage", {}))

        content = data["content"]
        session.append_assistant(content)
        said = llm.text_of(content)

        if data.get("stop_reason") != "tool_use":
            text, imgs = await take_nudges()
            if not (text or imgs):
                return said
            # The owner spoke while the model was finishing; deliver that reply and
            # keep going instead of ending the turn.
            if said:
                await notify(said)
            session.append_nudge(text, imgs)
            continue

        # Text the model wrote alongside its tool calls; only the final turn's text
        # is returned to the caller, so deliver this now or the owner never sees it.
        if said:
            await notify(said)

        calls = [block for block in content if block.get("type") == "tool_use"]
        session.running = calls
        outputs = await asyncio.gather(
            *(registry.run(block["name"], block.get("input", {})) for block in calls),
            return_exceptions=True,
        )
        session.running = []

        results = []
        restart = None
        for block, output in zip(calls, outputs):
            if isinstance(output, Restart):
                restart = output
                output = "reloaded successfully - welcome back"
            elif isinstance(output, BaseException):
                raise output
            results.append({"type": "tool_result", "tool_use_id": block["id"], "content": output})

        if restart:
            # Append every tool_result before unwinding, or the saved turn ends on an
            # unanswered tool_use and 400s when the resume replays it.
            session.append_tool_results(results)
            raise restart

        text, imgs = await take_nudges()
        session.append_tool_results(results, text, imgs)
