from dataclasses import dataclass

TRANSPORTS = {}


class Transport:
    name = ""

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if cls.name:
            TRANSPORTS[cls.name] = cls

    async def ready(self):
        # Override where send() only works once run() has connected.
        return

    async def owner_channel(self):
        # Where unaddressed work, such as a dropped event file, reports.
        raise NotImplementedError


@dataclass
class Inbound:
    # The transport resolves its own quirks first: audio is raw bytes, not a
    # Discord attachment; images are (media_type, bytes) pairs.
    channel_id: int
    text: str
    audio: bytes | None = None
    images: list | None = None
    quote: str | None = None
    # Paths of other attachments, already saved to disk.
    files: list | None = None


def pick(answer, options, multi_select):
    # Map a numbered reply to option labels for text transports that render an ask
    # as a numbered list. None when it isn't a clean pick, so the caller falls back
    # to the raw text.
    numbers = answer.split(",") if multi_select else [answer]
    labels = []
    for number in numbers:
        number = number.strip()
        if not number.isdigit() or not 1 <= int(number) <= len(options):
            return None
        labels.append(options[int(number) - 1]["label"])
    return ", ".join(labels)
