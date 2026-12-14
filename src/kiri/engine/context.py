import base64
import platform
import socket

from kiri import clock, config
from kiri.engine import llm


def environment():
    return (
        f"Runtime: host {socket.gethostname()}, {platform.system()}. "
        f"Your long-term memory is flat files under {config.MEMORY_DIR}; "
        "read and update it with the shell (rg, cat, write)."
    )


def _image_block(media_type, data):
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": media_type,
            "data": base64.b64encode(data).decode(),
        },
    }


class Session:
    def __init__(self, channel_id, base_system):
        self.channel_id = channel_id
        self.base_system = base_system
        self.messages = []
        self.summary = ""
        self.notes = []
        # Messages compaction cut, waiting for the store to archive them on save.
        self.archived = []
        self.last_input_tokens = 0
        # Tool calls in flight, for the owner's heartbeat. Never persisted.
        self.running = []

    def system(self):
        # Ordered segments, stable first. A caching provider breakpoints the last
        # one, so nothing per-request may appear here.
        parts = [self.base_system, environment()]
        if self.summary:
            parts.append("Summary of earlier conversation:\n" + self.summary)
        return parts

    def _blocks(self, text, images):
        blocks = [_image_block(media_type, data) for media_type, data in images or []]
        if text:
            blocks.append({"type": "text", "text": text})
        return blocks

    def unanswered(self):
        # Checkpoints land at the top of each model request, so a saved session that
        # ends on a user turn is one whose request never got its response. A shutdown
        # mid tool call saves one that ends on the call instead.
        if self._dangling_tool_results():
            return True
        return bool(self.messages) and self.messages[-1]["role"] == "user"

    def note(self, text):
        # Something delivered outside this conversation, such as a job's output.
        # Folded into the next owner turn rather than appended now: a turn may be
        # mid-flight, and a message of its own would break role alternation.
        self.notes.append(text)

    def append_user(self, text, images=None):
        if self.notes:
            text = "\n\n".join([*self.notes, text])
            self.notes = []
        dated = f"{text}\n\nToday is {clock.today()} ({config.TIMEZONE})."
        seals = self._dangling_tool_results()
        if seals or images:
            # Any list content forces the block form: a seal folds an interrupted
            # turn's tool_result in here, or the request 400s on the dangling call
            # and two user turns stack back to back.
            self.messages.append({"role": "user", "content": [*seals, *self._blocks(dated, images)]})
            return
        self.messages.append({"role": "user", "content": dated})

    def append_assistant(self, content):
        self.messages.append({"role": "assistant", "content": content})

    def append_nudge(self, text, images=None):
        blocks = self._blocks(text, images)
        if not blocks:
            return
        if not self.messages or self.messages[-1]["role"] != "user":
            self.messages.append({"role": "user", "content": blocks})
            return

        last = self.messages[-1]
        content = last["content"]
        if isinstance(content, str):
            if not images:
                last["content"] = f"{content}\n\n{text}"
                return
            content = [{"type": "text", "text": content}]
        last["content"] = [*content, *blocks]

    def append_tool_results(self, results, text="", images=None):
        self.messages.append({"role": "user", "content": [*results, *self._blocks(text, images)]})
        # Usage only reports after a request, so a batch of large results would overflow
        # the window on the very request meant to measure it. Roughly 3 chars per token.
        self.last_input_tokens += sum(len(_flat(block.get("content", ""))) for block in results) // 3

    def _dangling_tool_results(self):
        # A restart can cut a turn between an assistant tool_use and its result; the
        # next request 400s on the unanswered tool_use unless something answers it.
        if not self.messages:
            return []
        last = self.messages[-1]
        if last["role"] != "assistant" or isinstance(last["content"], str):
            return []
        return [
            {"type": "tool_result", "tool_use_id": b["id"], "content": "interrupted by a restart"}
            for b in last["content"]
            if b.get("type") == "tool_use"
        ]

    def seal_dangling_tools(self):
        results = self._dangling_tool_results()
        if results:
            self.append_tool_results(results)

    def record_usage(self, usage):
        # input_tokens is only the uncached remainder; on its own it reports a full
        # context as tiny and compaction never fires.
        total = (
            usage.get("input_tokens", 0)
            + usage.get("cache_creation_input_tokens", 0)
            + usage.get("cache_read_input_tokens", 0)
        )
        if total:
            self.last_input_tokens = total

    async def maybe_compact(self):
        if self.last_input_tokens < config.COMPACT_AT * config.MODEL_CONTEXT:
            return

        cut = self._safe_cut()
        if cut <= 0:
            self._shrink_tool_results()
            return

        # Summarize before dropping the span: if the summary call fails, the turn
        # keeps its full history rather than losing the cut messages with no brief.
        self.summary = await self._summarize(self.messages[:cut])
        self.archived.extend(self.messages[:cut])
        self.messages = self.messages[cut:]

    def _safe_cut(self):
        # Walk back to a real user turn: the retained tail must not start on an
        # orphan tool_result, which has to follow its assistant tool_use.
        cut = len(self.messages) - config.KEEP_RECENT
        while cut > 0 and not _is_user_turn(self.messages[cut]):
            cut -= 1
        return cut

    def _shrink_tool_results(self):
        # One long turn has no user turn to cut at, so its older tool output is trimmed
        # in place instead. The newest results stay whole: the model has not read them.
        for i, message in enumerate(self.messages[: -config.KEEP_RECENT]):
            if isinstance(message["content"], str):
                continue
            blocks = [
                {**block, "content": _stub(block.get("content", ""))} if block.get("type") == "tool_result" else block
                for block in message["content"]
            ]
            self.messages[i] = {**message, "content": blocks}

    async def _summarize(self, old):
        transcript = render(old)
        prior = f"Existing summary:\n{self.summary}\n\n" if self.summary else ""
        instruction = (
            "Summarize the conversation below into a dense, factual brief that "
            "preserves decisions, open threads, and any facts needed to continue. "
            "No preamble, no commentary."
        )
        messages = [{"role": "user", "content": f"{prior}{instruction}\n\n{transcript}"}]
        # Deliberately not record_usage(): this call's input size is the
        # pre-compaction transcript, which would immediately re-trigger compaction.
        data = await llm.summarize(instruction, messages, model=config.SUMMARY_MODEL)
        return llm.text_of(data["content"])


def _is_user_turn(message):
    return message["role"] == "user" and isinstance(message["content"], str)


def render(messages):
    lines = []
    for m in messages:
        content = m["content"]
        if isinstance(content, str):
            lines.append(f"{m['role']}: {content}")
            continue
        for block in content:
            kind = block.get("type")
            if kind == "text":
                lines.append(f"{m['role']}: {block['text']}")
            elif kind == "tool_use":
                lines.append(f"{m['role']} -> tool {block['name']}({block.get('input', {})})")
            elif kind == "tool_result":
                lines.append(f"tool_result: {_stub(block.get('content', ''))}")
            elif kind == "image":
                lines.append(f"{m['role']}: [image]")
    return "\n".join(lines)


def _flat(content):
    if isinstance(content, str):
        return content
    return " ".join(b.get("text", "[image]") for b in content)


def _stub(content):
    content = _flat(content)
    if len(content) <= 500:
        return content
    return f"{content[:500]} [... {len(content) - 500} more chars]"
