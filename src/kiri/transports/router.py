import asyncio

from kiri.transports.base import Transport


class Router(Transport):
    # Runs discord and a point transport (photon or terminal) in one process.
    # Their channel id spaces are disjoint -- discord speaks in snowflakes, a
    # point transport pins the single owner DM to channel 0 -- so sessions and
    # jobs land on separate conversations and every stored channel id routes
    # back to its surface across restarts with no bookkeeping.
    # ponytail: routing assumes exactly discord + one point transport; a second
    # point transport (two channel-0 claimants) needs real routing state.
    def __init__(self, discord, point):
        self._discord = discord
        self._point = point
        self.name = f"{discord.name},{point.name}"
        self.style = discord.style

    def _route(self, channel_id):
        return self._point if channel_id == 0 else self._discord

    async def run(self, on_message, commands):
        # One surface crashing cancels the other and surfaces the error: the
        # process is the unit of failure, systemd is the supervisor.
        async with asyncio.TaskGroup() as group:
            group.create_task(self._discord.run(on_message, commands))
            group.create_task(self._point.run(on_message, commands))

    async def ready(self):
        await self._discord.ready()
        await self._point.ready()

    async def owner_channel(self):
        return await self._discord.owner_channel()

    async def send(self, channel_id, text):
        await self._route(channel_id).send(channel_id, text)

    async def send_file(self, channel_id, path):
        return await self._route(channel_id).send_file(channel_id, path)

    async def ask(self, channel_id, question, options, multi_select):
        return await self._route(channel_id).ask(channel_id, question, options, multi_select)

    def typing(self, channel_id):
        return self._route(channel_id).typing(channel_id)

    async def notify_owner(self, text):
        await self._discord.notify_owner(text)
        await self._point.notify_owner(text)
