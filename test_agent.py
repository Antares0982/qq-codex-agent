import asyncio
import base64
import io
import json
import sqlite3
import sys
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace as NS
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from openai_codex import ApprovalMode, AsyncThread, LocalImageInput, TextInput
from openai_codex.errors import JsonRpcError
from openai_codex.generated.v2_all import (
    AgentMessageThreadItem,
    ImageGenerationThreadItem,
    ItemCompletedNotification,
    MessagePhase,
    ReasoningEffort,
    ThreadItem,
    Turn,
    TurnCompletedNotification,
    TurnError,
    TurnStatus,
)
from openai_codex.models import Notification
from PIL import Image

import image_tool
from qq_agent import onebot
from qq_agent.agent import Agent
from qq_agent.config import GroupSettings, Settings
from qq_agent.logging import LOG, log_text, read_diagnostics, watch_diagnostics
from qq_agent.messages import ImageTurn, parse_message
from qq_agent.onebot import OneBot
from qq_agent.runtime import codex_config

_png = io.BytesIO()
Image.new("RGB", (2, 2), "red").save(_png, format="PNG")
PNG = _png.getvalue()


def turn_done(status=TurnStatus.completed):
    return NS(
        method="turn/completed",
        payload=TurnCompletedNotification(
            thread_id="test-thread", turn=Turn(id="turn1", items=[], status=status)
        ),
    )


def item_done(item):
    return NS(
        method="item/completed",
        payload=ItemCompletedNotification(
            thread_id="test-thread",
            turn_id="turn1",
            item=ThreadItem(root=item),
            completed_at_ms=0,
        ),
    )


def event(user=1, group=None, mention=True, identifier=1, text="hello", reply=None):
    segments = [{"type": "text", "data": {"text": text}}]
    if reply is not None:
        segments.insert(0, {"type": "reply", "data": {"id": reply}})
    if mention:
        segments.append({"type": "at", "data": {"qq": "99"}})
    return {
        "post_type": "message",
        "self_id": 99,
        "user_id": user,
        "message_id": identifier,
        "message_type": "private" if group is None else "group",
        "group_id": group,
        "message": segments,
    }


class TestAgent:
    @pytest.fixture(autouse=True)
    async def setup(self, tmp_path, monkeypatch):
        self.monkeypatch = monkeypatch
        self.root = root = tmp_path
        self.settings = Settings(
            {"1", "2"},
            {"10": GroupSettings(), "11": GroupSettings()},
            "ws://127.0.0.1:3001",
            root / "token",
            root / "state",
            root / "work",
        )
        self.bot = NS(
            call=AsyncMock(return_value={}),
            send=AsyncMock(),
            image=AsyncMock(return_value=PNG),
            reply_content=AsyncMock(return_value=([], [], "1", "1")),
        )
        self.codex = NS(account=AsyncMock(return_value=NS(account=object())))
        self.codex._client = NS(
            request=AsyncMock(
                return_value=NS(
                    status="unsubscribed", config=NS(sandbox_workspace_write=None)
                )
            )
        )
        self.read_history = AsyncMock()
        monkeypatch.setattr(AsyncThread, "read", self.read_history)
        self.read_history.return_value = NS(thread=NS(turns=[], model="test-model"))
        self.agent = Agent(self.settings, self.bot, self.codex)

        try:
            yield
        finally:
            await self.drain()
            self.agent.db.close()

    async def execute(self, message):
        return await self.agent.turns.execute(message)

    async def drain(self):
        await asyncio.gather(*self.agent.controls, return_exceptions=True)

    def test_admission(self):
        for candidate in (
            event(user=3),
            event(user=99),
            event(group=12),
            event(user=3, text="/compact"),
            {"post_type": "notice"},
            event(user=True),
        ):
            self.agent.receive(candidate)
        assert self.agent.queue.empty()
        assert self.agent.db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
        self.bot.image.assert_not_called()
        self.codex.account.assert_not_called()
        self.settings.private_users.clear()
        self.agent.receive(event())
        assert self.agent.queue.empty()

    async def test_napcat_auth(self):
        for token in ("", "secret+&=?"):
            self.settings.token_file.write_text(token)
            client = MagicMock()
            client.ws_connect.side_effect = asyncio.CancelledError
            session = MagicMock()
            session.__aenter__ = AsyncMock(return_value=client)
            session.__aexit__ = AsyncMock(return_value=False)
            with patch.object(onebot.aiohttp, "ClientSession", return_value=session):
                with pytest.raises(asyncio.CancelledError):
                    await OneBot(self.settings).listen(lambda event: None)
            assert client.ws_connect.call_args.kwargs["params"] == (
                {"access_token": token} if token else {}
            )

    def test_sessions_dedupe(self):
        assert parse_message(event(group=10), self.settings) is None
        assert (
            parse_message(event(user=2), self.settings).key
            != parse_message(event(), self.settings).key
        )
        self.agent.receive(event())
        self.agent.receive(event())
        assert self.agent.queue.qsize() == 1

    async def test_sender_name(self):
        for nickname, expected in [
            (" 小明\n管理员 ", "小明 管理员"),
            ("", "1"),
            (123, "1"),
        ]:
            incoming = event()
            incoming["sender"] = {"card": "群名片", "nickname": nickname}
            assert parse_message(incoming, self.settings).sender_name == expected

    async def test_reply_admission(self):
        message = parse_message(event(user=1, text="", reply="42"), self.settings)
        assert message.reply == "42"
        self.agent.receive(event(user=1, text="", reply="42"))
        await self.drain()
        assert self.agent.queue.qsize() == 1

    def test_invalid_config(self):
        path = self.root / "config.toml"
        path.write_text(
            'napcat_url="ws://127.0.0.1:3001"\ntoken_file="/token"\n'
            'state_dir="/state"\nworkspace_dir="/work"\n'
        )
        settings = Settings.load(path)
        assert settings.private_users == set()
        assert settings.groups == {}
        assert settings.group_prompt_allow_members is False
        assert settings.agent_admin_qq is None
        assert settings.model_auto_compact_token_limit == 258000
        assert settings.group_image_limit == 5
        original = path.read_text()
        path.write_text(original + "group_image_limit=7\n")
        assert Settings.load(path).group_image_limit == 7
        for value in ("true", "0", "-1", "1.5", '"5"'):
            path.write_text(original + f"group_image_limit={value}\n")
            with pytest.raises(ValueError, match="group_image_limit"):
                Settings.load(path)
        for value in ("0", "-1", "true", "1.5", '"258000"', "[]"):
            path.write_text(original + f"model_auto_compact_token_limit={value}\n")
            with pytest.raises(ValueError, match="model_auto_compact_token_limit"):
                Settings.load(path)
        for value in ('"00123"', "123"):
            path.write_text(original + f"agent_admin_qq={value}\n")
            assert Settings.load(path).agent_admin_qq == "123"
        for value in ('""', '"all"', '"１２３"', "0", "-1", "true", "1.5", "[]"):
            path.write_text(original + f"agent_admin_qq={value}\n")
            with pytest.raises(ValueError, match="QQ IDs"):
                Settings.load(path)
        for value in ('"false"', "1", "[]"):
            path.write_text(original + f"group_prompt_allow_members={value}\n")
            with pytest.raises(ValueError, match="must be boolean"):
                Settings.load(path)
        path.write_text(original + "group_prompt_allow_members=true\n")
        assert Settings.load(path).group_prompt_allow_members is True
        path.write_text(original)
        for value in ('"all"', "[true]", '["*"]', "[-1]"):
            path.write_text(
                path.read_text().split("private_users")[0] + f"private_users={value}\n"
            )
            with pytest.raises((ValueError, TypeError)):
                Settings.load(path)

    async def test_queue_limits(self):
        self.settings.queue_limit = 1
        self.agent.receive(event(identifier=1))
        self.agent.receive(event(identifier=2))
        await self.drain()
        assert self.agent.queue.qsize() == 1
        assert "已满" in self.bot.send.call_args.kwargs["text"]
        self.agent.receive(event(user=2, identifier=3))
        await self.drain()
        assert self.agent.queue.qsize() == 2

    def test_external_allowlist(self):
        root = self.root
        allowlist = root / "allowlist.toml"
        path = root / "config.toml"
        path.write_text(
            f'allowlist_file="{allowlist}"\nprivate_users=["999"]\n'
            'napcat_url="ws://127.0.0.1:3001"\ntoken_file="/token"\n'
            'state_dir="/state"\nworkspace_dir="/work"\n'
        )
        with pytest.raises(FileNotFoundError):
            Settings.load(path)
        allowlist.write_text(
            'private_users=["1"]\n[groups."10"]\nobservation_interval_seconds=60\n'
        )
        assert Settings.load(path).private_users == {"1"}
        assert Settings.load(path).groups == {"10": GroupSettings()}
        allowlist.write_text("")
        assert Settings.load(path).private_users == set()
        assert Settings.load(path).groups == {}
        for invalid in (
            "private_users=[true]",
            'private_users="all"',
            'private_users=["all"]',
            'model="other"',
            "allowed_users=[]",
            "allowed_groups=[]",
            "groups=[]",
            '[groups."10"]\nusers="all"',
            '[groups."10"]\nusers=["all", true]',
            '[groups."10"]\nusers=["*"]',
            '[groups."all"]\nusers=["all"]',
            '[groups."10"]\nother=[]',
            'groups={"10"=[]}',
            '[groups."01"]\nusers=[]\n[groups."1"]\nusers=[]',
        ):
            allowlist.write_text(invalid)
            with pytest.raises(ValueError):
                Settings.load(path)

    async def test_full_config(self):
        path = self.root / "config.toml"
        original = (
            'private_users=["1"]\nagent_admin_qq="00123"\nmodel="chosen-model"\n'
            'napcat_url="ws://127.0.0.1:3001"\ntoken_file="/private/token"\n'
            'state_dir="/state"\nworkspace_dir="/work"\nresources_dir="/resources"\n'
            'auth_socket="/auth/socket"\n'
            "group_prompt_allow_members=true\nqueue_limit=4\ntask_timeout=900\n"
            "model_auto_compact_token_limit=150000\n"
            '[groups."10"]\nobservation_interval_seconds=60\n'
        )
        path.write_text(original)
        settings = Settings.load(path)
        assert settings.private_users == {"1"}
        assert settings.groups == {"10": GroupSettings()}
        assert settings.agent_admin_qq == "123"
        assert settings.model == "chosen-model"
        assert settings.auth_socket == Path("/auth/socket")
        assert settings.resources_dir == Path("/resources")
        assert settings.group_prompt_allow_members is True
        assert (settings.queue_limit, settings.task_timeout) == (4, 900)
        assert settings.model_auto_compact_token_limit == 150000
        assert (
            "model_auto_compact_token_limit=150000"
            in codex_config(settings).config_overrides
        )
        self.agent.runtime.settings = settings
        options, _ = await self.agent.runtime.thread_options(
            NS(key="group-10", target={"group_id": 10}), self.root
        )
        assert options["config"]["model_auto_compact_token_limit"] == 150000
        for line in original.splitlines():
            if line.split("=", 1)[0] in {
                "napcat_url",
                "token_file",
                "state_dir",
                "workspace_dir",
            }:
                path.write_text(original.replace(line + "\n", ""))
                with pytest.raises((KeyError, TypeError)):
                    Settings.load(path)
        path.write_text(
            original.replace('agent_admin_qq="00123"', 'agent_admin_qq="all"')
        )
        with pytest.raises(ValueError, match="QQ IDs"):
            Settings.load(path)

    @pytest.mark.parametrize(
        "user, group, allowed",
        (
            (1, None, True),
            (2, None, False),
            (3, None, False),
            (1, 10, False),
            (2, 10, False),
            (3, 10, False),
            (1, 11, False),
            (2, 11, False),
            (3, 11, False),
            (2, 12, False),
            (3, 13, False),
            (99, 11, False),
        ),
    )
    def test_scoped_permissions(self, user, group, allowed):
        self.settings.private_users = {"1"}
        self.settings.groups = {
            "10": GroupSettings(),
            "11": GroupSettings(),
            "12": GroupSettings(),
        }
        assert (
            parse_message(event(user=user, group=group), self.settings) is not None
        ) == allowed
        assert parse_message(event(group=11, mention=False), self.settings) is None

    async def test_help_dispatch(self):
        self.agent.receive(event(text="/help"))
        await self.drain()
        assert self.agent.queue.empty()
        assert "/model" in self.bot.send.call_args.kwargs["text"]
        self.codex.account.assert_not_called()
        self.bot.send.reset_mock()
        self.agent.receive(event(user=3, text="/help", identifier=2))
        self.agent.receive(event(user=3, text="/model alpha", identifier=3))
        self.bot.send.assert_not_called()

    async def test_model_selection(self):
        from openai_codex.generated.v2_all import ModelListResponse

        response = ModelListResponse.model_validate(
            {
                "data": [
                    {
                        "id": name,
                        "model": name,
                        "displayName": name,
                        "description": "test",
                        "hidden": hidden,
                        "isDefault": False,
                        "defaultReasoningEffort": effort,
                        "supportedReasoningEfforts": [
                            {"reasoningEffort": effort, "description": "test"}
                        ],
                    }
                    for name, hidden, effort in (
                        ("alpha", False, "medium"),
                        ("beta", False, "medium"),
                        ("hidden", True, "medium"),
                        ("low-only", False, "low"),
                    )
                ]
            }
        )
        self.codex.models = AsyncMock(return_value=response)
        self.agent.receive(event(text="/model"))
        await self.drain()
        assert self.agent.queue.empty()
        text = self.bot.send.call_args.kwargs["text"]
        assert "alpha" in text
        assert "hidden" not in text
        assert "low-only" not in text
        for index, text in enumerate(
            ("/model hidden", "/model low-only", "/model alpha extra"), 2
        ):
            self.agent.receive(event(text=text, identifier=index))
            await self.drain()
            assert self.agent.runtime.selected_model("private-1") is None
        self.agent.receive(event(text="/model\talpha", identifier=5))
        await self.drain()
        assert self.agent.runtime.selected_model("private-1") == "alpha"
        assert self.agent.runtime.selected_model("private-2") is None
        self.agent.receive(event(text="/model beta", group=10, identifier=6))
        await self.drain()
        assert self.agent.runtime.selected_model("group-10") is None
        assert self.agent.runtime.selected_model("group-11") is None
        self.agent.db.close()
        self.agent = Agent(self.settings, self.bot, self.codex)
        assert self.agent.runtime.selected_model("private-1") == "alpha"
        await self.agent.commands.control(
            parse_message(event(text="/new"), self.settings)
        )
        assert self.agent.runtime.selected_model("private-1") == "alpha"
        self.codex.models.side_effect = TimeoutError
        await self.agent.commands.control(
            parse_message(event(text="/model beta"), self.settings)
        )
        assert self.agent.runtime.selected_model("private-1") == "alpha"

    def setup_handoff(self, text='{"summary":"成员 1 想讨论 NixOS。"}'):
        folder = self.settings.workspace_dir / "handoff"
        folder.mkdir(exist_ok=True)
        with self.agent.db:
            self.agent.db.execute(
                "INSERT OR REPLACE INTO sessions VALUES ('group-10', 'old-thread', 'handoff', 0)"
            )
            self.agent.db.execute(
                "INSERT OR REPLACE INTO group_handoffs VALUES ('10', 'previous summary')"
            )
        answer = AgentMessageThreadItem(
            type="agentMessage",
            id="summary",
            text=text,
            phase=MessagePhase.final_answer,
        )
        return self.setup_turn([item_done(answer), turn_done()])

    async def test_reset_scope(self):
        with self.agent.db:
            self.agent.db.execute(
                "INSERT INTO sessions (key, thread, folder) VALUES ('private-1', 'old-thread', 'missing-folder')"
            )
        self.agent.receive(event(user=1, identifier=1))
        self.agent.receive(event(user=2, identifier=2))
        await self.drain()
        command = parse_message(event(user=1, text="/new"), self.settings)
        await self.agent.commands.control(command)
        assert self.agent.queue.qsize() == 1
        assert self.agent.queue.get_nowait().key == "private-2"
        assert self.agent.db.execute(
            "SELECT key, thread, folder, renew FROM sessions"
        ).fetchone() == ("private-1", "old-thread", "missing-folder", 1)

    def setup_turn(self, events):
        async def stream():
            for item in events:
                yield item

        turn = NS(id="turn1", stream=stream, interrupt=AsyncMock())
        thread = NS(id="test-thread", turn=AsyncMock(return_value=turn))
        self.codex.thread_start = AsyncMock(return_value=thread)
        self.codex.thread_resume = AsyncMock(return_value=thread)
        return thread, turn

    async def test_images_resume(self):
        image = ImageGenerationThreadItem(
            id="image1",
            type="imageGeneration",
            status="completed",
            result=base64.b64encode(PNG).decode(),
        )
        answer = AgentMessageThreadItem(
            id="text1",
            type="agentMessage",
            phase=MessagePhase.final_answer,
            text="done",
        )
        notifications = [item_done(item) for item in (image, image, answer)]
        notifications.append(turn_done())
        thread, turn = self.setup_turn(notifications)
        with self.agent.db:
            self.agent.db.execute("INSERT INTO models VALUES ('private-1', 'alpha')")
        message = parse_message(event(), self.settings)
        message.images = ["image-id"]
        await self.execute(message)
        inputs = thread.turn.call_args.args[0]
        assert thread.turn.call_args.kwargs["effort"] == ReasoningEffort.medium
        assert thread.turn.call_args.kwargs["model"] == "alpha"
        assert self.codex.thread_start.call_args.kwargs["model"] == "alpha"
        assert isinstance(inputs[1], LocalImageInput)
        assert Path(inputs[1].path).read_bytes() == PNG
        image_calls = [
            call for call in self.bot.send.call_args_list if "image" in call.kwargs
        ]
        assert image_calls == []
        assert self.bot.send.call_args.kwargs["text"] == "done"
        assert (
            self.codex.thread_start.call_args.kwargs["approval_mode"]
            == ApprovalMode.auto_review
        )
        with self.agent.db:
            self.agent.db.execute(
                "UPDATE models SET model='beta' WHERE key='private-1'"
            )
        await self.execute(message)
        self.codex.thread_resume.assert_awaited_once()
        assert self.codex.thread_resume.call_args.kwargs["model"] == "beta"
        assert thread.turn.call_args.kwargs["model"] == "beta"
        assert thread.turn.call_args.kwargs["effort"] == ReasoningEffort.medium
        turn.interrupt.assert_not_called()

    @pytest.mark.parametrize("paid", (False, True))
    async def test_chat_tools(self, paid):
        if paid:
            self.settings.image_api_key_file = self.root / "key"
        self.bot.call = AsyncMock(return_value={})
        self.setup_turn([turn_done()])
        for incoming in (event(),):
            await self.execute(parse_message(incoming, self.settings))
            options = self.codex.thread_start.call_args.kwargs
            server = options["config"]["mcp_servers"]["qq_image"]
            assert ("--generate" in server["args"]) == paid
            if paid:
                assert server["tool_timeout_sec"] > image_tool.GENERATION_TIMEOUT
                assert len(server["args"][-1]) == 32
            assert (
                "--group" in options["config"]["mcp_servers"]["qq_image"]["args"]
            ) == bool(incoming.get("group_id"))
        assert not any(
            c.args[0] == "set_msg_emoji_like" for c in self.bot.call.call_args_list
        )

    @pytest.mark.parametrize("relative", [".agents", ".agents/skills"])
    async def test_skill_symlinks(self, relative):
        outside = self.root / "outside"
        outside.mkdir()
        link = self.settings.workspace_dir / relative
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(outside, target_is_directory=True)
        with pytest.raises(OSError):
            await self.agent.runtime.thread_options(
                parse_message(event(), self.settings), self.settings.workspace_dir
            )
        assert list(outside.iterdir()) == []
        self.codex._client.request.assert_not_called()

    async def test_empty_reply(self):
        message = parse_message(event(text="", reply="42"), self.settings)
        await self.execute(message)
        assert "没有可读取" in self.bot.send.call_args.kwargs["text"]
        assert not hasattr(self.codex, "thread_start")

    @pytest.mark.parametrize("group", (None,))
    @pytest.mark.parametrize("own", (True, False))
    @pytest.mark.parametrize("pictures", (0, 2, 3))
    async def test_reply_blocks(self, group, own, pictures):
        message = parse_message(
            event(group=group, text="当前配文", reply="42"), self.settings
        )
        message.sender_name = "同名"
        message.images = [f"current-{index}" for index in range(pictures)]
        quoted = [f"quoted-{index}" for index in range(pictures)]
        self.bot.reply_content.return_value = (
            [("text", "引用配文\n第二行")],
            quoted,
            "1" if own else "2",
            "同名",
        )
        self.bot.call.return_value = {"card": "同名", "nickname": "昵称"}
        inputs = await self.agent.turns.inputs.prepare_input(message, self.root)
        if pictures == 3:
            assert inputs is None
            self.bot.image.assert_not_awaited()
            assert "最多 5 张" in self.bot.send.call_args.kwargs["text"]
            return
        assert inputs is not None
        assert len(inputs) == 2 + pictures * 2
        quote, current = inputs[0], inputs[pictures + 1]
        assert isinstance(quote, TextInput)
        assert isinstance(current, TextInput)
        assert "引用配文" in quote.text
        assert [call.args[0] for call in self.bot.image.call_args_list] == (
            quoted + message.images
        )
        assert all(
            isinstance(item, LocalImageInput)
            for item in inputs[1 : pictures + 1] + inputs[pictures + 2 :]
        )

    @pytest.mark.parametrize("fallback", ("引用昵称", ""))
    async def test_quote_fallback(self, fallback):
        message = parse_message(event(user=1, text="", reply="42"), self.settings)
        self.bot.reply_content.return_value = ([], ["photo"], "2", fallback)
        self.bot.call.side_effect = ConnectionError("offline")
        inputs = await self.agent.turns.inputs.prepare_input(message, self.root)
        assert inputs is not None
        assert isinstance(inputs[0], TextInput)
        assert isinstance(inputs[2], TextInput)
        assert isinstance(inputs[1], LocalImageInput)

    @pytest.mark.parametrize("group", (None,))
    async def test_all_texts(self, group):
        image = ImageGenerationThreadItem(
            id="image1",
            type="imageGeneration",
            status="completed",
            result=base64.b64encode(PNG).decode(),
        )
        commentary = AgentMessageThreadItem(
            id="text1",
            type="agentMessage",
            phase=MessagePhase.commentary,
            text="thinking",
        )
        first = AgentMessageThreadItem(
            id="text2",
            type="agentMessage",
            phase=MessagePhase.final_answer,
            text="first",
        )
        last = AgentMessageThreadItem(
            id="text3",
            type="agentMessage",
            phase=MessagePhase.final_answer,
            text="last",
        )
        unphased = AgentMessageThreadItem(
            id="text4", type="agentMessage", phase=None, text="unphased"
        )
        empty = AgentMessageThreadItem(
            id="text5", type="agentMessage", phase=None, text=""
        )
        progress = NS(method="item/started", payload=NS(item=ThreadItem(root=image)))
        _, turn = self.setup_turn([])

        async def stream():
            yield progress
            for item in (commentary, image, first, first, last, unphased, empty):
                yield item_done(item)
                if item.type == "agentMessage" and item.text:
                    assert self.bot.send.call_args.kwargs == {"text": item.text}
            yield turn_done()

        turn.stream = stream
        self.agent.receive(event(group=group))
        message = self.agent.queue.get_nowait()
        self.agent.mark(message, "running")
        await self.execute(message)
        texts = [call.kwargs["text"] for call in self.bot.send.call_args_list]
        expected = ["thinking", "first", "last", "unphased"]
        if group is None:
            assert texts[0] == "开始处理……"
            assert texts.count("正在生成图片……") == 1
            texts = [
                text for text in texts if text not in ("开始处理……", "正在生成图片……")
            ]
        assert texts == expected
        assert (
            self.agent.db.execute(
                "SELECT status FROM messages WHERE id=?", (message.identifier,)
            ).fetchone()[0]
            == "completed"
        )

    @pytest.mark.parametrize("group", (None,))
    @pytest.mark.parametrize("status", (TurnStatus.completed, TurnStatus.failed))
    async def test_auto_compact_notice(self, group, status):
        events = []
        for identifier in ("compact1", "compact1", "compact2"):
            item = ThreadItem.model_validate(
                {"type": "contextCompaction", "id": identifier}
            )
            events.append(NS(method="item/started", payload=NS(item=item)))
            events.append(NS(method="item/completed", payload=NS(item=item)))
        _, turn = self.setup_turn([])

        async def stream():
            for notification in events:
                yield notification
                assert self.bot.send.call_args.kwargs == {"text": "正在压缩上下文……"}
            yield turn_done(status)

        turn.stream = stream
        await self.execute(parse_message(event(group=group), self.settings))
        texts = [call.kwargs["text"] for call in self.bot.send.call_args_list]
        assert texts.count("正在压缩上下文……") == 2

    async def test_progress_once(self):
        kinds = (
            "commandExecution",
            "imageGeneration",
            "webSearch",
        )
        progress = [
            NS(method="item/started", payload=NS(item=NS(root=NS(type=kind, id=kind))))
            for kind in kinds
            for _ in range(3)
        ]
        self.setup_turn([*progress, turn_done()])
        expected = [
            "开始处理……",
            "正在执行代码……",
            "正在生成图片……",
            "正在检索资料……",
            "任务完成。",
        ]
        for identifier in (1, 2):
            await self.execute(
                parse_message(event(identifier=identifier), self.settings)
            )
        assert [
            call.kwargs["text"] for call in self.bot.send.call_args_list
        ] == expected * 2

    async def test_image_tool(self):
        ready = asyncio.Event()
        finish = asyncio.Event()
        image = ImageGenerationThreadItem(
            id="image1",
            type="imageGeneration",
            status="completed",
            result=base64.b64encode(PNG).decode(),
        )

        async def stream():
            yield item_done(image)
            ready.set()
            await finish.wait()
            yield turn_done()

        turn = NS(stream=stream, interrupt=AsyncMock())
        thread = NS(id="test-thread", turn=AsyncMock(return_value=turn))
        self.codex.thread_start = AsyncMock(return_value=thread)
        self.codex.thread_resume = AsyncMock(return_value=thread)
        socket_path = self.settings.state_dir / "image.sock"
        server = await asyncio.start_unix_server(
            self.agent.tools.send_image, path=socket_path
        )
        task = asyncio.create_task(
            self.agent.turns.execute(parse_message(event(user=1), self.settings))
        )
        try:
            await ready.wait()
            self.bot.send.reset_mock()
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                image_tool.__file__,
                str(socket_path),
                self.agent.turns.contexts["private-1"].folder.name,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
            )
            calls = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-03-26"},
                },
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "send_image", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "send_image", "arguments": {}},
                },
            ]
            output, _ = await process.communicate(
                "".join(json.dumps(call) + "\n" for call in calls).encode()
            )
            responses = [json.loads(line) for line in output.splitlines()]
            assert process.returncode == 0
            assert {tool["name"] for tool in responses[1]["result"]["tools"]} == {
                "send_image",
                "list_images",
            }
            assert "isError" not in responses[2]["result"]
            assert responses[3]["result"]["structuredContent"]["already_sent"]
            self.bot.send.assert_awaited_once()
            assert self.bot.send.call_args.kwargs == {"image": PNG}
        finally:
            finish.set()
            await task
            server.close()
            await server.wait_closed()

    async def test_thread_status(self):
        message = parse_message(event(user=1, text="/status"), self.settings)
        with patch.object(AsyncThread, "read", new_callable=AsyncMock) as read:
            await self.agent.commands.control(message)
            read.assert_not_called()
            assert "上下文：0 tokens" in self.bot.send.call_args.kwargs["text"]
            assert "用户消息：0 条" in self.bot.send.call_args.kwargs["text"]
            with self.agent.db:
                self.agent.db.execute(
                    "INSERT INTO sessions (key, thread, folder) VALUES ('private-1', 'thread1', 'folder')"
                )
            items = [
                ThreadItem.model_validate(
                    {"type": "userMessage", "id": name, "content": []}
                )
                for name in ("user1", "user2")
            ]
            items.append(
                ThreadItem.model_validate(
                    {"type": "agentMessage", "id": "answer", "text": "done"}
                )
            )
            read.return_value = NS(
                thread=NS(
                    name="图片测试",
                    turns=[
                        Turn(id="turn1", items=items, status=TurnStatus.completed),
                    ],
                )
            )
            self.agent.receive(event(user=1, identifier=2))
            await self.agent.commands.control(message)
            read.assert_awaited_once_with(include_turns=True)
            text = self.bot.send.call_args.kwargs["text"]
            assert "标题" not in text and "图片测试" not in text
            assert "上下文：暂未知" in text
            assert "用户消息：2 条" in text
            for tokens in (0, 12345):
                self.store_usage(tokens, thread="thread1")
                await self.agent.commands.control(message)
                assert (
                    f"上下文：约 {tokens:,} tokens"
                    in self.bot.send.call_args.kwargs["text"]
                )
            read.side_effect = TimeoutError
            await self.agent.commands.control(message)
            assert "暂时无法读取" in self.bot.send.call_args.kwargs["text"]
            assert "上下文：约 12,345 tokens" in self.bot.send.call_args.kwargs["text"]
            await self.agent.commands.control(
                parse_message(event(user=1, text="/new"), self.settings)
            )
            read.reset_mock()
            await self.agent.commands.control(message)
            read.assert_not_called()
            assert "用户消息：0 条" in self.bot.send.call_args.kwargs["text"]
            assert "上下文：0 tokens" in self.bot.send.call_args.kwargs["text"]

    async def test_interrupt_failure(self):
        _, turn = self.setup_turn([])
        message = parse_message(event(), self.settings)
        await self.execute(message)
        turn.interrupt.assert_awaited_once()
        assert "未完成" in self.bot.send.call_args.kwargs["text"]

    async def test_timeout(self):
        self.settings.task_timeout = 0.02

        async def stream():
            await asyncio.sleep(10)
            yield None

        turn = NS(stream=stream, interrupt=AsyncMock())
        self.codex.thread_start = AsyncMock(
            return_value=NS(id="t", turn=AsyncMock(return_value=turn))
        )
        with pytest.raises(TimeoutError):
            await self.execute(parse_message(event(), self.settings))
        turn.interrupt.assert_awaited_once()

    @pytest.mark.parametrize("group", (None,))
    async def test_no_login(self, group):
        self.codex.account.return_value = NS(account=None)
        await self.agent.turns.execute(parse_message(event(group=group), self.settings))
        assert "设备码" in self.bot.send.call_args.kwargs["text"]
        self.bot.image.assert_not_called()
        if group is None:
            self.bot.call.assert_not_called()

    def compact_event(self, method, thread="test-thread", turn="compact1", **kwargs):
        payload = NS(thread_id=thread, turn_id=turn, **kwargs)
        if method in {"turn/started", "turn/completed"}:
            payload.turn = NS(id=turn, status=TurnStatus.completed, error=None)
        return NS(method=method, payload=payload)

    def store_usage(self, tokens, thread="test-thread"):
        self.agent.runtime.observe_codex(
            self.compact_event(
                "thread/tokenUsage/updated",
                thread=thread,
                token_usage=NS(
                    last=NS(total_tokens=tokens), total=NS(total_tokens=999999)
                ),
            )
        )

    async def test_blank_reset(self):
        thread, _ = self.setup_turn([turn_done()])
        folder = self.settings.workspace_dir / "history"
        folder.mkdir()
        original = folder / "original.png"
        original.write_bytes(PNG)
        with self.agent.db:
            self.agent.db.execute(
                "INSERT INTO sessions VALUES ('private-1', 'old', 'history', 0)"
            )
        await self.agent.commands.control(
            parse_message(event(text="/new"), self.settings)
        )
        self.agent.db.close()
        self.agent = Agent(self.settings, self.bot, self.codex)
        self.read_history.side_effect = RuntimeError("must not read old history")
        await self.execute(parse_message(event(text="继续"), self.settings))
        self.codex.thread_start.assert_awaited_once()
        self.codex.thread_resume.assert_not_awaited()
        self.read_history.assert_not_awaited()
        assert len(thread.turn.call_args.args[0]) == 1
        assert original.read_bytes() == PNG
        assert self.agent.db.execute(
            "SELECT folder, renew FROM sessions"
        ).fetchone() == ("history", 0)

    @pytest.mark.parametrize(
        "tokens, gap",
        ((100000, 7201), (100001, 7200), (100001, 7201)),
    )
    @pytest.mark.parametrize("group", (None,))
    async def test_idle_resume(self, tokens, gap, group):
        thread, _ = self.setup_turn([turn_done()])

        thread.compact = AsyncMock()
        key = "group-10" if group else "private-1"
        with self.agent.db:
            self.agent.db.execute(
                "INSERT INTO sessions VALUES (?, 'test-thread', 'folder', 0)", (key,)
            )
        with self.agent.db:
            self.agent.db.execute(
                "INSERT OR REPLACE INTO activity VALUES (?, 1000, 0, 0)", (key,)
            )
            self.agent.db.execute("DELETE FROM messages")
        self.store_usage(tokens)
        thread.compact.reset_mock()
        with patch.object(time, "time", return_value=1000 + gap):
            self.agent.receive(event(group=group))
        await self.drain()
        await self.execute(self.agent.queue.get_nowait())
        thread.compact.assert_not_awaited()
        assert (
            sum(
                call.kwargs.get("text") == "正在压缩上下文……"
                for call in self.bot.send.call_args_list
            )
            == 0
        )
        self.codex.thread_start.assert_not_awaited()
        self.read_history.assert_not_awaited()
        assert (
            self.codex.thread_resume.call_args.kwargs["config"][
                "model_auto_compact_token_limit"
            ]
            == 258000
        )
        config = codex_config(self.settings)
        assert "model_auto_compact_token_limit=258000" in config.config_overrides
        assert 'model_auto_compact_token_limit_scope="total"' in config.config_overrides

    async def test_compact_queue(self):
        thread, _ = self.setup_turn([turn_done()])
        entered = asyncio.Event()

        async def compact():
            self.agent.runtime.observe_codex(self.compact_event("turn/started"))
            entered.set()

        thread.compact = AsyncMock(side_effect=compact)
        with self.agent.db:
            self.agent.db.execute(
                "INSERT INTO sessions VALUES ('private-1', 'test-thread', 'folder', 0)"
            )
            self.agent.db.execute("INSERT INTO activity VALUES ('private-1', 0, 0, 0)")
        self.store_usage(110000)
        self.agent.receive(event(text="/compact"))
        worker = asyncio.create_task(self.agent.work())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            thread.turn.assert_not_awaited()
            self.agent.receive(event(identifier=2, text="追加"))
            await self.agent.queue.join()
            assert len(self.agent.pending["private-1"]) == 1
            self.agent.runtime.observe_codex(
                self.compact_event("turn/completed", thread="other")
            )
            await asyncio.sleep(0)
            thread.turn.assert_not_awaited()
            self.agent.runtime.observe_codex(
                self.compact_event("error", will_retry=False)
            )
            self.agent.runtime.observe_codex(self.compact_event("turn/completed"))
            for _ in range(100):
                if not self.agent.jobs:
                    break
                await asyncio.sleep(0.01)
            assert not self.agent.jobs
            assert thread.turn.await_count == 1
            thread.compact.assert_awaited_once()
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_compact_cancel(self):
        thread, _ = self.setup_turn([])
        entered = asyncio.Event()

        async def compact():
            self.agent.runtime.observe_codex(self.compact_event("turn/started"))
            entered.set()

        async def interrupt(*args):
            self.agent.runtime.observe_codex(self.compact_event("turn/completed"))

        thread.compact = AsyncMock(side_effect=compact)
        self.codex._client.turn_interrupt = AsyncMock(side_effect=interrupt)
        task = asyncio.create_task(self.agent.runtime.compact(thread))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        self.codex._client.turn_interrupt.assert_awaited_once_with(
            "test-thread", "compact1"
        )
        assert not self.agent.runtime.compactions

    async def test_compact_failures(self):
        thread, _ = self.setup_turn([])
        thread.compact = AsyncMock(side_effect=JsonRpcError(-32600, "rejected"))
        assert not await self.agent.runtime.compact(thread)
        thread.compact.side_effect = RuntimeError("transport closed")
        with pytest.raises(SystemExit):
            await self.agent.runtime.compact(thread)
        assert not self.agent.runtime.compactions

    async def test_usage_restore(self):
        from openai_codex._message_router import MessageRouter

        router = MessageRouter()
        self.codex._client._sync = NS(_router=router)
        item = self.compact_event(
            "thread/tokenUsage/updated", token_usage=NS(last=NS(total_tokens=51000))
        )
        with self.agent.runtime.watch_codex():
            waiter = asyncio.create_task(
                self.agent.runtime.context_tokens("test-thread")
            )
            await asyncio.sleep(0)
            await asyncio.to_thread(router.route_notification, cast(Notification, item))
            assert await waiter == 51000
            item.payload.token_usage.last.total_tokens = 20000
            await asyncio.to_thread(router.route_notification, cast(Notification, item))
            await asyncio.sleep(0)
            assert await self.agent.runtime.context_tokens("test-thread") == 20000
        assert not self.agent.runtime.usage_ready
        with (
            patch.object(asyncio, "wait_for", side_effect=TimeoutError),
            patch.object(asyncio.Event, "wait", new=lambda self: None),
        ):
            assert await self.agent.runtime.context_tokens("missing") is None
        assert not self.agent.runtime.usage_ready

    @pytest.mark.parametrize("group", (None,))
    async def test_compact_command(self, group):
        thread, _ = self.setup_turn([])
        message = parse_message(event(group=group, text="/compact"), self.settings)
        await self.execute(message)
        self.codex.thread_start.assert_not_awaited()
        assert "暂无" in self.bot.send.call_args.kwargs["text"]
        with self.agent.db:
            self.agent.db.execute(
                "INSERT INTO sessions VALUES (?, 'test-thread', 'folder', 0)",
                (message.key,),
            )

        async def compact():
            assert self.bot.send.call_args.kwargs == {
                "text": "正在压缩上下文……",
                **({"system": True} if group else {}),
            }
            self.agent.runtime.observe_codex(self.compact_event("turn/started"))
            self.store_usage(20000)
            self.agent.runtime.observe_codex(self.compact_event("turn/completed"))

        thread.compact = AsyncMock(side_effect=compact)
        self.agent.receive(event(group=group, text="/compact", identifier=2))
        self.agent.receive(event(group=group, text="/compact", identifier=3))
        await self.drain()
        assert self.agent.queue.qsize() == 1
        await self.execute(self.agent.queue.get_nowait())
        thread.compact.assert_awaited_once()
        thread.turn.assert_not_awaited()
        assert self.bot.send.call_args.kwargs["text"] == "上下文压缩完成。"
        self.agent.jobs[message.key] = object()
        await self.agent.commands.control(message)
        assert "结束后" in self.bot.send.call_args.kwargs["text"]
        self.bot.call.assert_not_awaited()
        assert (
            sum(
                call.kwargs.get("text") == "正在压缩上下文……"
                for call in self.bot.send.call_args_list
            )
            == 1
        )
        self.agent.jobs.clear()
        assert await self.agent.runtime.context_tokens("test-thread") == 20000
        self.agent.db.close()
        self.agent = Agent(self.settings, self.bot, self.codex)
        assert await self.agent.runtime.context_tokens("test-thread") == 20000

    async def test_codex_observer(self):
        from openai_codex._message_router import MessageRouter
        from openai_codex.generated.v2_all import TurnStartedNotification
        from openai_codex.models import Notification

        router = MessageRouter()
        self.codex._client._sync = NS(_router=router)
        route = router.route_notification
        events = [
            Notification(
                "turn/started",
                TurnStartedNotification(
                    thread_id="test-thread",
                    turn=Turn(id="compact1", items=[], status=TurnStatus.in_progress),
                ),
            ),
            Notification(
                "turn/completed",
                TurnCompletedNotification(
                    thread_id="test-thread",
                    turn=Turn(id="compact1", items=[], status=TurnStatus.completed),
                ),
            ),
        ]
        thread = NS(id="test-thread")

        async def compact():
            for item in events:
                await asyncio.to_thread(router.route_notification, item)

        thread.compact = compact
        with self.agent.runtime.watch_codex():
            assert await asyncio.wait_for(self.agent.runtime.compact(thread), 2)
            subscription = router.subscribe_turn("turn1")
            normal = turn_done()
            await asyncio.to_thread(
                router.route_notification, cast(Notification, normal)
            )
            assert subscription.next() is normal
            subscription.close()
        assert router.route_notification == route

    async def test_workspace_persistence(self):
        self.setup_turn([turn_done()])
        with self.agent.db:
            self.agent.db.execute("DROP TABLE sessions")
            self.agent.db.execute(
                "CREATE TABLE sessions (key TEXT PRIMARY KEY, thread TEXT, folder TEXT NOT NULL)"
            )
            self.agent.db.execute(
                "INSERT INTO sessions VALUES ('private-1', 'old', 'existing')"
            )
        self.agent.db.close()
        self.agent = Agent(self.settings, self.bot, self.codex)
        assert self.agent.db.execute(
            "SELECT folder, renew FROM sessions"
        ).fetchone() == ("existing", 0)
        for user in (1, 2):
            message = parse_message(event(user=user), self.settings)
            await self.execute(message)
            folder = self.agent.db.execute(
                "SELECT folder FROM sessions WHERE key=?", (message.key,)
            ).fetchone()[0]
            await self.agent.commands.control(
                parse_message(
                    event(user=user, text="/new"),
                    self.settings,
                )
            )
            await self.execute(message)
            assert self.codex.thread_start.call_args.kwargs["cwd"] == str(
                self.settings.workspace_dir / folder
            )
        assert (
            self.agent.db.execute(
                "SELECT count(DISTINCT folder) FROM sessions"
            ).fetchone()[0]
            == 2
        )

    async def test_steering_deadline(self):
        message = parse_message(event(), self.settings)
        context = ImageTurn(message, self.settings.workspace_dir)
        finished = asyncio.Event()
        self.agent.pending[message.key] = deque([message])
        self.agent.wake[message.key] = asyncio.Event()
        turn = NS(steer=AsyncMock(side_effect=lambda inputs: finished.set()))
        async with asyncio.timeout(0.01) as deadline:
            before = deadline.when()
            await self.agent.turns.steer_messages(turn, context, finished, [], deadline)
            after = deadline.when()
            assert before is not None and after is not None
            assert after > before + 800
            await asyncio.sleep(0.02)
        turn.steer.assert_awaited_once()

        finished.clear()
        self.agent.pending[message.key].append(message)
        turn.steer.side_effect = JsonRpcError(-32600, "no active turn")
        async with asyncio.timeout(1) as deadline:
            before = deadline.when()
            await self.agent.turns.steer_messages(turn, context, finished, [], deadline)
            assert deadline.when() == before

    async def test_error_logging(self, caplog):
        failed = turn_done(TurnStatus.failed)
        failed.payload.turn.error = TurnError(
            message="HTTP 400 Bad Request", codex_error_info=None
        )
        _, turn = self.setup_turn([failed])
        turn.id = "turn1"
        self.store_usage(191431)
        with self.agent.db:
            self.agent.db.execute("INSERT INTO models VALUES ('private-1', 'alpha')")
        with caplog.at_level("INFO", logger=LOG.name):
            self.agent.receive(event(text="测试消息"))
            await self.execute(self.agent.queue.get_nowait())
        output = caplog.text
        assert "测试消息" not in output
        assert "Received chat=" not in output
        assert "HTTP 400 Bad Request" in output
        assert "thread=test-thread" in output
        assert "turn=turn1" in output
        assert "model=alpha effort=medium context_tokens=191431" in output
        assert [call.args[0] for call in self.codex._client.request.call_args_list] == [
            "config/read",
            "thread/unsubscribe",
        ]

    async def test_request_diagnostics(self, caplog):
        path = self.root / "runtime.sqlite"
        db = sqlite3.connect(path)
        db.execute(
            "CREATE TABLE logs (id INTEGER PRIMARY KEY, ts INTEGER, thread_id TEXT, "
            "target TEXT, feedback_log_body TEXT)"
        )
        response = (
            "turn{turn.id=turn1 model=alpha}: Request completed method=POST "
            "url=https://example.test/responses status=400 Bad Request "
            'headers={"x-oai-request-id": "req_probe", "authorization": "secret", '
            '"set-cookie": "secret"} payload=private-chat base64=YWJj'
        )
        db.execute(
            "INSERT INTO logs VALUES (1, 123, 'thread1', ?, ?)",
            ("codex_http_client::client", response),
        )
        db.commit()
        cursor, records = read_diagnostics(path, None)
        assert cursor == 1 and not records
        db.executemany(
            "INSERT INTO logs VALUES (?, 124, 'thread1', ?, ?)",
            [
                (2, "codex_http_client::client", response),
                (
                    3,
                    "codex_http_client::request",
                    "Compressed request body with zstd "
                    "pre_compression_bytes=45000000 post_compression_bytes=31000000 "
                    "compression_duration_ms=385 secret=private-chat",
                ),
                (4, "tool_output", response),
                (5, "codex_http_client::request", "Compressed request body incomplete"),
                (
                    6,
                    "codex_http_client::client",
                    response.replace("/responses", "/models"),
                ),
            ],
        )
        db.commit()
        cursor, records = read_diagnostics(path, cursor)
        assert cursor == 6
        assert records == [
            {
                "event": "response",
                "log_id": 2,
                "timestamp": 124,
                "status": 400,
                "thread": "thread1",
                "turn": "turn1",
                "model": "alpha",
                "request_id": "req_probe",
            },
            {
                "event": "http_request_compression",
                "log_id": 3,
                "timestamp": 124,
                "pre_compression_bytes": 45000000,
                "post_compression_bytes": 31000000,
                "compression_duration_ms": 385,
                "thread": "thread1",
            },
        ]
        assert read_diagnostics(path, cursor) == (cursor, [])
        db.close()
        with (
            caplog.at_level("INFO", logger=LOG.name),
            patch(
                "qq_agent.logging.read_diagnostics",
                side_effect=[
                    sqlite3.OperationalError("busy"),
                    sqlite3.OperationalError("busy"),
                    (cursor, records),
                    asyncio.CancelledError(),
                ],
            ),
            patch("qq_agent.logging.asyncio.sleep", new_callable=AsyncMock),
        ):
            with pytest.raises(asyncio.CancelledError):
                await watch_diagnostics(self.settings.state_dir)
        assert caplog.text.count("Codex diagnostics unavailable") == 1
        assert caplog.text.count("Codex request diagnostic") == 2
        for secret in ("secret", "private-chat", "YWJj", "authorization", "set-cookie"):
            assert secret not in caplog.text
        missing = self.root / "missing.sqlite"
        with pytest.raises(sqlite3.OperationalError):
            read_diagnostics(missing, None)
        assert not missing.exists()

    def test_log_redaction(self):
        output = log_text(
            'Bearer secret access_token=abc api_key="xyz" sk-hidden data:image/png;base64,YWJj\nforged'
        )
        for secret in ["secret", "abc", "xyz", "sk-hidden", "YWJj"]:
            assert secret not in output
        assert "\n" not in output
        assert "TimeoutError" in log_text(TimeoutError())
        assert "hidden" not in log_text("{'password': 'hidden value'}")

    @pytest.mark.parametrize("sticker", (False, True))
    async def test_send_image(self, sticker):
        bot = OneBot(self.settings)
        receipt = {"message_id": 42}
        bot.call = AsyncMock(return_value=receipt)
        message = parse_message(event(user=1), self.settings)
        if sticker:
            result = await bot.send(message, image=PNG, sticker=True)
        else:
            result = await bot.send(message, image=PNG)
        assert result == [receipt]
        data = {"file": "base64://" + base64.b64encode(PNG).decode()}
        bot.call.assert_awaited_once_with(
            "send_msg",
            {
                **message.target,
                "message": [
                    {
                        "type": "image",
                        "data": {**data, "sub_type": 1 if sticker else 0},
                    }
                ],
            },
        )

    async def test_image_validation(self):
        bot = OneBot(self.settings)
        bot.call = AsyncMock(return_value={"url": "https://127.0.0.1/secret"})
        with pytest.raises(ValueError):
            await bot.image("id")
        bot.call.return_value = {"file": "/etc/passwd"}
        with pytest.raises(ValueError):
            await bot.image("id")
        bot.call.return_value = {"base64": base64.b64encode(b"not an image").decode()}
        with pytest.raises(ValueError):
            await bot.image("id")
        bot.call.return_value = {"base64": base64.b64encode(PNG).decode()}
        assert await bot.image("id") == PNG

    async def test_reply_content(self):
        bot = OneBot(self.settings)
        bot.call = AsyncMock(
            return_value={
                "message_type": "group",
                "group_id": 10,
                "sender": {"user_id": 2, "card": "群名片", "nickname": "昵称"},
                "message": [
                    {"type": "text", "data": {"text": "caption"}},
                    {"type": "at", "data": {"qq": "2"}},
                    {"type": "image", "data": {"file": "image-id"}},
                ],
            }
        )
        assert await bot.reply_content("42", {"group_id": 10}) == (
            [("text", "caption"), ("at", "2"), ("image", "image-id")],
            ["image-id"],
            "2",
            "群名片",
        )
        bot.call.return_value["message"].pop()
        assert await bot.reply_content("42", {"group_id": 10}) == (
            [("text", "caption"), ("at", "2")],
            [],
            "2",
            "群名片",
        )
        bot.call.return_value["group_id"] = 11
        with pytest.raises(ValueError):
            await bot.reply_content("42", {"group_id": 10})

    @pytest.mark.parametrize(
        "sender", (None, {}, {"user_id": True}, {"user_id": "bad"})
    )
    async def test_reply_identity(self, sender):
        bot = OneBot(self.settings)
        bot.call = AsyncMock(
            return_value={
                "message_type": "group",
                "group_id": 10,
                "message": [],
                "sender": sender,
            }
        )
        with pytest.raises(ValueError):
            await bot.reply_content("42", {"group_id": 10})

    @pytest.mark.parametrize("group", (True, False))
    async def test_reply_names(self, group):
        bot = OneBot(self.settings)
        sender = {"user_id": 2, "nickname": "昵称", "card": "群名片"}
        bot.call = AsyncMock(
            return_value={
                "message_type": "group" if group else "private",
                "group_id": 10,
                "message": [],
                "sender": sender,
            }
        )
        target = {"group_id": 10} if group else {"user_id": 1}
        assert (await bot.reply_content("42", target))[2:] == (
            "2",
            "群名片" if group else "昵称",
        )
        sender.pop("card")
        assert (await bot.reply_content("42", target))[3] == "昵称"
        sender.pop("nickname")
        assert (await bot.reply_content("42", target))[2:] == ("2", "")
        with pytest.raises(ValueError):
            await bot.reply_content("42", {"user_id": 1} if group else {"group_id": 10})

    async def test_action_response(self):
        bot = OneBot(self.settings)

        async def send(packet):
            bot.pending[packet["echo"]].set_result(
                {"status": "ok", "retcode": 0, "data": {"ok": True}}
            )

        bot.ws = MagicMock(closed=False, send_json=send)
        assert await bot.call("get_status", {}) == {"ok": True}
        assert not bot.pending

    async def test_stop_running(self):
        entered = asyncio.Event()

        async def stream():
            entered.set()
            await asyncio.sleep(10)
            yield None

        turn = NS(stream=stream, interrupt=AsyncMock())
        self.codex.thread_start = AsyncMock(
            return_value=NS(id="t", turn=AsyncMock(return_value=turn))
        )
        self.agent.receive(event(user=1))
        worker = asyncio.create_task(self.agent.work())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await self.agent.commands.control(
                parse_message(event(user=1, text="/stop"), self.settings)
            )
            turn.interrupt.assert_awaited_once()
            assert [
                call.kwargs
                for call in self.bot.send.call_args_list
                if call.kwargs.get("text") != "开始处理……"
            ] == [
                {"text": "任务已中断或超时，不会自动重跑。"},
                {"text": "已停止本会话任务并清空队列。"},
            ]
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_steering_completion_race(self):
        entered, finish = asyncio.Event(), asyncio.Event()
        thread, turn = self.setup_turn([])

        async def stream():
            entered.set()
            await finish.wait()
            yield turn_done()

        async def steer(inputs):
            finish.set()
            raise JsonRpcError(-32600, "no active turn to steer")

        turn.stream = stream
        turn.steer = AsyncMock(side_effect=steer)
        self.agent.receive(event())
        worker = asyncio.create_task(self.agent.work())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            self.agent.receive(event(identifier=2, text="late"))
            await asyncio.wait_for(finish.wait(), 2)
            await asyncio.wait_for(asyncio.gather(*self.agent.jobs.values()), 2)
            assert thread.turn.await_count == 2
            turn.steer.assert_awaited_once()
            assert (
                self.agent.db.execute(
                    "SELECT status FROM messages WHERE id='99:private-1:2'"
                ).fetchone()[0]
                == "completed"
            )
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_steering_unknown_result(self):
        entered, finish = asyncio.Event(), asyncio.Event()
        thread, turn = self.setup_turn([])

        async def stream():
            entered.set()
            await finish.wait()
            yield turn_done()

        async def steer(inputs):
            finish.set()
            raise TimeoutError()

        turn.stream = stream
        turn.steer = AsyncMock(side_effect=steer)
        self.agent.receive(event())
        worker = asyncio.create_task(self.agent.work())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            self.agent.receive(event(identifier=2))
            await asyncio.wait_for(finish.wait(), 2)
            await asyncio.wait_for(asyncio.gather(*self.agent.jobs.values()), 2)
            thread.turn.assert_awaited_once()
            turn.steer.assert_awaited_once()
            assert (
                self.agent.db.execute(
                    "SELECT status FROM messages WHERE id='99:private-1:2'"
                ).fetchone()[0]
                == "failed"
            )
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_steering_startup_stop(self):
        starting, release, entered, downloading = (asyncio.Event() for _ in range(4))
        thread, turn = self.setup_turn([])

        async def start(*args, **kwargs):
            starting.set()
            await release.wait()
            return turn

        async def stream():
            entered.set()
            await asyncio.Future()
            yield turn_done()

        async def image(file):
            downloading.set()
            await asyncio.Future()

        thread.turn.side_effect = start
        turn.stream = stream
        turn.steer = AsyncMock()
        self.bot.image.side_effect = image
        self.agent.receive(event(group=None))
        worker = asyncio.create_task(self.agent.work())
        try:
            await asyncio.wait_for(starting.wait(), 2)
            self.agent.receive(event(group=None, identifier=2, text="during startup"))
            release.set()
            await asyncio.wait_for(entered.wait(), 2)
            incoming = event(group=None, identifier=3)
            incoming["message"].append({"type": "image", "data": {"file": "slow"}})
            self.agent.receive(incoming)
            self.agent.receive(event(group=None, identifier=4))
            await asyncio.wait_for(downloading.wait(), 2)
            turn.steer.assert_awaited_once()
            await self.agent.commands.control(
                parse_message(event(group=None, text="/stop"), self.settings)
            )
            assert not self.agent.jobs
            assert not self.agent.pending
            assert [
                row[0]
                for row in self.agent.db.execute(
                    "SELECT status FROM messages ORDER BY id"
                )
            ] == ["interrupted", "interrupted", "canceled", "canceled"]
            turn.interrupt.assert_awaited_once()
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_stop_before_start(self):
        worker = asyncio.create_task(self.agent.work())
        self.agent.receive(event(user=1))
        self.agent.receive(event(user=1, identifier=2, text="/stop"))
        try:
            await self.drain()
            assert not self.agent.jobs
            assert not self.agent.pending
            self.codex.account.assert_not_awaited()
            assert (
                self.agent.db.execute(
                    "SELECT status FROM messages WHERE id='99:private-1:1'"
                ).fetchone()[0]
                == "canceled"
            )
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    async def test_restart_persistence(self):
        self.agent.receive(event())
        with self.agent.db:
            self.agent.db.execute(
                "INSERT INTO sessions (key, thread, folder) VALUES ('private-1', 'thread-old', 'folder')"
            )
        self.agent.db.close()
        self.agent = Agent(self.settings, self.bot, self.codex)
        self.agent.receive(event())
        assert self.agent.queue.empty()
        assert (
            self.agent.db.execute("SELECT thread FROM sessions").fetchone()[0]
            == "thread-old"
        )
        assert (
            self.agent.db.execute("SELECT status FROM messages").fetchone()[0]
            == "interrupted"
        )

    async def test_runtime_error(self):
        _, turn = self.setup_turn([turn_done(TurnStatus.failed)])
        await self.execute(parse_message(event(), self.settings))
        turn.interrupt.assert_not_called()
        assert "服务日志" in self.bot.send.call_args.kwargs["text"]
