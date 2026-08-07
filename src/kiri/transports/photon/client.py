import os

import grpc

from kiri.transports.photon.v1 import attachment_service_pb2 as attpb
from kiri.transports.photon.v1 import attachment_service_pb2_grpc as attgrpc
from kiri.transports.photon.v1 import chat_service_pb2 as chatpb
from kiri.transports.photon.v1 import chat_service_pb2_grpc as chatgrpc
from kiri.transports.photon.v1 import event_service_pb2 as eventpb
from kiri.transports.photon.v1 import event_service_pb2_grpc as eventgrpc
from kiri.transports.photon.v1 import message_service_pb2 as msgpb
from kiri.transports.photon.v1 import message_service_pb2_grpc as msggrpc
from kiri.transports.photon.v1 import message_types_pb2 as mt


def chat_guid(handle):
    # Direct-chat GUID the gateway routes on. `any` lets the server pick the
    # service (iMessage, falling back to SMS); the handle is an E.164 phone or
    # email. Group chats use `any;+;<group-id>` and are out of scope here.
    return f"any;-;{handle}"


def _sequence(frame):
    return frame.sequence if frame.HasField("sequence") else None


class Client:
    # Thin async wrapper over the generated iMessage gRPC stubs. Auth rides as an
    # `authorization: Bearer` header pulled fresh from Tokens on every call, so a
    # renewed token takes effect without rebuilding the channel.
    def __init__(self, tokens):
        self._tokens = tokens
        self._channel = None
        self._messages = None
        self._chats = None
        self._events = None
        self._attachments = None

    async def connect(self):
        address = await self._tokens.address()
        self._channel = grpc.aio.secure_channel(address, grpc.ssl_channel_credentials())
        self._messages = msggrpc.MessageServiceStub(self._channel)
        self._chats = chatgrpc.ChatServiceStub(self._channel)
        self._events = eventgrpc.EventServiceStub(self._channel)
        self._attachments = attgrpc.AttachmentServiceStub(self._channel)

    async def _auth(self):
        return (("authorization", f"Bearer {await self._tokens.bearer()}"),)

    async def send_text(self, guid, text):
        await self._messages.SendTextMessage(
            msgpb.SendTextMessageRequest(chat_guid=guid, text=text), metadata=await self._auth()
        )

    async def send_file(self, guid, path):
        with open(path, "rb") as file:
            data = file.read()
        upload = await self._attachments.UploadAttachment(
            attpb.UploadAttachmentRequest(file_name=os.path.basename(path), data=data),
            metadata=await self._auth(),
        )
        attachment = mt.AttachmentRef(attachment_guid=upload.attachment.guid)
        await self._messages.SendAttachmentMessage(
            msgpb.SendAttachmentMessageRequest(chat_guid=guid, attachment=attachment),
            metadata=await self._auth(),
        )

    async def set_typing(self, guid, is_typing):
        await self._chats.SetTyping(
            chatpb.SetTypingRequest(chat_guid=guid, is_typing=is_typing), metadata=await self._auth()
        )

    async def subscribe(self):
        # Live durable message events for every chat the line observes. Yields
        # (sequence, MessageChangeEvent); heartbeat frames carry no change and are
        # skipped. Raises AioRpcError when the stream drops -- the caller reconnects.
        stream = self._messages.SubscribeMessageEvents(
            msgpb.SubscribeMessageEventsRequest(), metadata=await self._auth()
        )
        async for frame in stream:
            if frame.HasField("message_changed"):
                yield _sequence(frame), frame.message_changed

    async def catch_up(self, after_sequence):
        # Finite replay of the durable log after a disconnect: every message event
        # with after_sequence < sequence <= head, then the stream ends. Feed the
        # last sequence back here on reconnect, then resume subscribe() gap-free.
        stream = self._events.CatchUpEvents(
            eventpb.CatchUpEventsRequest(after_sequence=after_sequence), metadata=await self._auth()
        )
        async for frame in stream:
            if frame.HasField("message_changed"):
                yield _sequence(frame), frame.message_changed

    async def close(self):
        if self._channel is not None:
            await self._channel.close()
            self._channel = None
