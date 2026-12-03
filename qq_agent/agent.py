import asyncio
import contextlib
import time
from collections import deque

from .cleanup import Cleanup
from .commands import Commands
from .inputs import Inputs
from .logging import LOG
from .messages import is_command, parse_message
from .replies import Replies
from .runtime import Runtime
from .storage import open_database
from .tool_server import ToolServer
from .turns import Turns

THREAD_IDLE = 2 * 60 * 60


class Agent:
    def __init__(self, settings, bot, codex):
        self.settings = settings
        self.db = open_database(settings)
        self.queue = asyncio.Queue()
        self.jobs = {}
        self.pending = {}
        self.wake = {}
        self.controls = set()
        self.resetting = set()
        self.replies = Replies(bot)
        self.inputs = Inputs(bot, self.replies.safe_send)
        self.runtime = Runtime(settings, self.db, codex)
        self.turns = Turns(
            settings,
            self.db,
            codex,
            self.runtime,
            self.inputs,
            self.replies,
            self.pending,
            self.wake,
            self.resetting,
            self.mark,
        )
        self.commands = Commands(
            self.db,
            codex,
            self.runtime,
            self.replies.safe_send,
            self.queue,
            self.jobs,
            self.resetting,
            self.mark,
            self.cancel_chat,
        )
        self.tools = ToolServer(
            self.turns.contexts,
            self.turns.images,
            settings.image_api_key_file,
        )
        self.cleanup = Cleanup(
            settings, self.db, self.jobs, self.resetting, self.turns.contexts
        )

    def receive(self, event):
        message = parse_message(event, self.settings)
        if message is None:
            return
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO messages VALUES (?, 'received')",
                (message.identifier,),
            ).rowcount
        if not inserted:
            return
        if self.is_command(message):
            self.start_control(message)
            return
        reason = None
        if message.key in self.resetting:
            reason = "会话正在重置，请稍后重试。"
        elif message.unsupported:
            reason = "目前仅支持文本和图片。"
        elif len(message.images) > 5:
            reason = "每条消息最多 5 张图片。"
        elif not message.text and not message.images and message.reply is None:
            return
        elif (
            self.db.execute(
                "SELECT count(*) FROM messages WHERE status='queued' AND id LIKE ?",
                (f"{message.bot_id}:{message.key}:%",),
            ).fetchone()[0]
            >= self.settings.queue_limit
        ):
            reason = "任务队列已满，请稍后重试。"
        if reason:
            if len(self.controls) < 8:
                task = asyncio.create_task(self.replies.safe_send(message, reason))
                self.controls.add(task)
                task.add_done_callback(self.controls.discard)
            return
        now = time.time()
        row = self.db.execute(
            "SELECT received, message_gen, thread_gen FROM activity WHERE key=?",
            (message.key,),
        ).fetchone()
        message.generation = row[1] if row else 0
        if row and now - row[0] > THREAD_IDLE:
            message.generation += 1
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO activity VALUES (?, ?, ?, ?)",
                (message.key, now, message.generation, row[2] if row else 0),
            )
        self.queue.put_nowait(message)
        self.mark(message, "queued")

    def is_command(self, message):
        return is_command(message)

    def start_control(self, message):
        if len(self.controls) < 8:
            task = asyncio.create_task(self.control(message))
            self.controls.add(task)
            task.add_done_callback(self.controls.discard)

    async def control(self, message):
        await self.commands.control(message)

    def mark(self, message, status):
        LOG.info(
            "Message status chat=%s message=%s status=%s",
            message.key,
            message.identifier,
            status,
        )
        with self.db:
            self.db.execute(
                "UPDATE messages SET status=? WHERE id=?", (status, message.identifier)
            )

    async def chat_work(self, key):
        try:
            while self.pending[key]:
                message = self.pending[key].popleft()
                self.mark(message, "running")
                try:
                    await self.turns.execute(message)
                except TimeoutError:
                    pass
        finally:
            self.clear_chat(key)

    def clear_chat(self, key):
        for message in self.pending.pop(key):
            self.mark(message, "canceled")
        self.wake.pop(key)
        self.jobs.pop(key)

    async def work(self):
        try:
            while True:
                message = await self.queue.get()
                if message.key not in self.jobs:
                    self.pending[message.key] = deque()
                    self.wake[message.key] = asyncio.Event()
                    self.jobs[message.key] = asyncio.create_task(
                        self.chat_work(message.key)
                    )
                self.pending[message.key].append(message)
                self.wake[message.key].set()
                self.queue.task_done()
        finally:
            jobs = list(self.jobs.values())
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            for key in list(self.jobs):
                self.clear_chat(key)

    async def cancel_chat(self, key, identifier=None):
        self.turns.revoke_tools(key)
        retained = []
        while not self.queue.empty():
            queued = self.queue.get_nowait()
            self.queue.task_done()
            if queued.key != key:
                retained.append(queued)
            else:
                self.mark(queued, "canceled")
        for queued in retained:
            self.queue.put_nowait(queued)
        job = self.jobs.get(key)
        if job:
            job.cancel()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await job
            if self.jobs.get(key) is job:
                self.clear_chat(key)
