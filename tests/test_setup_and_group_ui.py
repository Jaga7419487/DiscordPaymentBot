from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from payment.group_ui import (
    GroupCreateView,
    GroupEditView,
    GroupMetaModal,
    handle_group_command,
    handle_groups_command,
)
from payment.guild_runtime import GuildRuntimeManager
from payment.setup_ui import (
    BaseCurrencyModal,
    SetupView,
    handle_setup_command,
    parse_setup_shorthand,
)
from payment.sync_worker import SyncWorker

TS = datetime(2026, 12, 26, 12, 0, 0, tzinfo=timezone.utc)


class FakeGuildRepo:
    """In-memory Firestore repository double recording guild CRUD and log calls."""

    def __init__(self, initial_guilds: dict[str, dict] | None = None) -> None:
        self.guilds: dict[str, dict] = {}
        for gid, data in (initial_guilds or {}).items():
            self.guilds[str(gid)] = {
                "config": dict(data.get("config", {})),
                "users": {k: dict(v) for k, v in data.get("users", {}).items()},
                "ledgers": {
                    k: {**v, "balances": dict(v.get("balances", {}))}
                    for k, v in data.get("ledgers", {}).items()
                },
            }
        self.logs: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def load_guild(self, guild_id: str) -> dict | None:
        gid = str(guild_id)
        data = self.guilds.get(gid)
        if data is None:
            return None
        return {
            "config": dict(data["config"]),
            "users": {k: dict(v) for k, v in data["users"].items()},
            "ledgers": {
                k: {**v, "balances": dict(v.get("balances", {}))}
                for k, v in data["ledgers"].items()
            },
        }

    def save_guild_setup(
        self,
        guild_id: str,
        *,
        payment_channel_id: int,
        log_channel_id: int,
        base_currency: str,
        timestamp: datetime,
        initial_users: dict[str, str | None] | None = None,
        is_reconfigure: bool = False,
    ) -> None:
        gid = str(guild_id)
        if not is_reconfigure:
            self.guilds[gid] = {
                "config": {
                    "active": True,
                    "setupComplete": True,
                    "createdAt": timestamp,
                    "updatedAt": timestamp,
                },
                "users": {
                    u: {"discordId": did, "createdAt": timestamp, "updatedAt": timestamp}
                    for u, did in (initial_users or {}).items()
                },
                "ledgers": {
                    "main": {
                        "name": "server",
                        "isMain": True,
                        "baseCurrency": base_currency,
                        "paymentChannelId": payment_channel_id,
                        "logChannelId": log_channel_id,
                        "balances": {u: 0.0 for u in (initial_users or {})},
                        "createdAt": timestamp,
                        "updatedAt": timestamp,
                    }
                },
            }
        else:
            g = self.guilds[gid]
            g["config"]["setupComplete"] = True
            g["config"]["updatedAt"] = timestamp
            main = g["ledgers"]["main"]
            main["baseCurrency"] = base_currency
            main["paymentChannelId"] = payment_channel_id
            main["logChannelId"] = log_channel_id
            main["updatedAt"] = timestamp
            for u, did in (initial_users or {}).items():
                g["users"][u] = {
                    "discordId": did,
                    "createdAt": timestamp,
                    "updatedAt": timestamp,
                }
                main["balances"][u] = 0.0

    def create_guild_ledger(self, guild_id: str, ledger_id: str, data: dict) -> None:
        gid = str(guild_id)
        copy_data = dict(data)
        copy_data["balances"] = dict(data.get("balances", {}))
        self.guilds[gid]["ledgers"][ledger_id] = copy_data

    def update_guild_ledger(
        self,
        guild_id: str,
        ledger_id: str,
        updates: dict,
        *,
        remove_members: list[str] | tuple[str, ...] = (),
    ) -> None:
        gid = str(guild_id)
        doc = self.guilds[gid]["ledgers"][ledger_id]
        for key, value in updates.items():
            if key.startswith("balances."):
                member = key.split(".", 1)[1]
                doc["balances"][member] = float(value)
            else:
                doc[key] = value
        for member in remove_members:
            doc["balances"].pop(member, None)

    def delete_guild_ledger(self, guild_id: str, ledger_id: str) -> None:
        self.guilds[str(guild_id)]["ledgers"].pop(ledger_id, None)

    def update_ledger_balances(
        self,
        guild_id: str,
        ledger_id: str,
        balances: dict[str, float],
        timestamp: datetime,
    ) -> None:
        doc = self.guilds[str(guild_id)]["ledgers"][ledger_id]
        for u, bal in balances.items():
            doc["balances"][u] = float(bal)
        doc["updatedAt"] = timestamp

    def write_guild_log(
        self,
        guild_id: str,
        log_type: str,
        channel: str,
        channel_id: int,
        entered_by: str,
        cmd: str,
        timestamp: datetime,
        *,
        ledger_id: str = "main",
        ledger_name: str = "server",
        **kwargs: Any,
    ) -> str:
        entry = {
            "guild_id": str(guild_id),
            "type": log_type,
            "channel": channel,
            "channel_id": channel_id,
            "entered_by": entered_by,
            "command": cmd,
            "timestamp": timestamp,
            "ledger_id": ledger_id,
            "ledger_name": ledger_name,
            **kwargs,
        }
        with self._lock:
            self.logs.append(entry)
        return f"log-{len(self.logs)}"


class FakeChannel:
    def __init__(
        self,
        channel_id: int,
        *,
        channel_type: discord.ChannelType = discord.ChannelType.text,
        fail_send: bool = False,
    ) -> None:
        self.id = channel_id
        self.type = channel_type
        self.fail_send = fail_send
        self.sent: list[dict[str, Any]] = []

    async def send(self, content: str | None = None, **kwargs: Any) -> FakeMessage:
        if self.fail_send:
            raise RuntimeError("Discord channel send failure")
        self.sent.append({"content": content, **kwargs})
        return FakeMessage(content or "", channel=self)


class FakeMessage:
    def __init__(
        self,
        content: str,
        *,
        channel: FakeChannel | None = None,
        fail_edit: bool = False,
    ) -> None:
        self.content = content
        self.channel = channel
        self.created_at = TS
        self.fail_edit = fail_edit
        self.edits: list[dict[str, Any]] = []

    async def edit(self, **kwargs: Any) -> None:
        if self.fail_edit:
            raise RuntimeError("Discord message edit failure")
        self.edits.append(kwargs)


class FakeGuild:
    def __init__(self, guild_id: int = 1001, channels: dict[int, FakeChannel] | None = None) -> None:
        self.id = guild_id
        self._channels = dict(channels or {})

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        return self._channels.get(channel_id)


class FakeBot:
    def __init__(self, channels: dict[int, FakeChannel] | None = None) -> None:
        self._channels = dict(channels or {})

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        return self._channels.get(channel_id)


class FakeContext:
    def __init__(
        self,
        content: str,
        *,
        guild: FakeGuild,
        channel: FakeChannel,
        author_id: int = 100,
        author_name: str = "jaga_discord",
    ) -> None:
        self.guild = guild
        self.channel = channel
        self.author = SimpleNamespace(id=author_id, name=author_name, display_name=author_name)
        self.message = FakeMessage(content, channel=channel)
        self.sent: list[dict[str, Any]] = []

    async def send(self, content: str | None = None, **kwargs: Any) -> FakeMessage:
        self.sent.append({"content": content, **kwargs})
        return FakeMessage(content or "", channel=self.channel)


class FakeFollowup:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send(self, content: str | None = None, **kwargs: Any) -> None:
        self.messages.append({"content": content, **kwargs})


class FakeInteractionResponse:
    def __init__(self, *, on_defer: Any = None) -> None:
        self._done = False
        self._on_defer = on_defer
        self.messages: list[dict[str, Any]] = []
        self.modals: list[discord.ui.Modal] = []
        self.deferred = False

    def is_done(self) -> bool:
        return self._done

    async def send_message(self, content: str | None = None, **kwargs: Any) -> None:
        self._done = True
        self.messages.append({"content": content, **kwargs})

    async def defer(self) -> None:
        self._done = True
        self.deferred = True
        if self._on_defer is not None:
            self._on_defer()

    async def send_modal(self, modal: discord.ui.Modal) -> None:
        self._done = True
        self.modals.append(modal)


class FakeInteraction:
    def __init__(
        self,
        *,
        user_id: int = 100,
        user_name: str = "jaga_discord",
        channel: FakeChannel | None = None,
        message: FakeMessage | None = None,
        on_defer: Any = None,
    ) -> None:
        self.user = SimpleNamespace(id=user_id, name=user_name, display_name=user_name)
        self.channel = channel or FakeChannel(111)
        self.message = message or FakeMessage("", channel=self.channel)
        self.response = FakeInteractionResponse(on_defer=on_defer)
        self.followup = FakeFollowup()


def _make_seeded_runtime(
    *,
    main_balances: dict[str, float] | None = None,
    users: dict[str, str | None] | None = None,
    base_currency: str = "HKD",
    payment_ch: int = 111,
    log_ch: int = 222,
    groups: dict[str, dict] | None = None,
) -> tuple[FakeGuildRepo, GuildRuntimeManager]:
    user_map = (
        users
        if users is not None
        else {
            "jaga": "100",
            "larry": "200",
            "tom": "300",
            "ryan": "400",
            "outsider": "500",
        }
    )
    balances = (
        dict(main_balances)
        if main_balances is not None
        else {u: 0.0 for u in user_map}
    )
    ledgers: dict[str, dict] = {
        "main": {
            "name": "server",
            "isMain": True,
            "baseCurrency": base_currency,
            "paymentChannelId": payment_ch,
            "logChannelId": log_ch,
            "balances": balances,
            "createdAt": TS,
            "updatedAt": TS,
        }
    }
    if groups:
        ledgers.update(groups)

    repo = FakeGuildRepo(
        initial_guilds={
            "1001": {
                "config": {
                    "active": True,
                    "setupComplete": True,
                    "createdAt": TS,
                    "updatedAt": TS,
                },
                "users": {
                    u: {"discordId": did, "createdAt": TS, "updatedAt": TS}
                    for u, did in user_map.items()
                },
                "ledgers": ledgers,
            }
        }
    )
    worker = SyncWorker(repo=repo)
    worker.start()
    runtime = GuildRuntimeManager(firebase_mgr=repo, sync_worker=worker)
    return repo, runtime


# ---------------------------------------------------------------------------
# Import isolation test
# ---------------------------------------------------------------------------


def test_setup_and_group_ui_import_isolation() -> None:
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PAYMENT_CHANNEL_ID", "LOG_CHANNEL_ID", "BOT_OWNER_ID")
    }
    env["PYTHONPATH"] = src_dir
    script = (
        "import sys; "
        "import payment.setup_ui; "
        "import payment.group_ui; "
        "assert 'firebase_manager' not in sys.modules, 'firebase_manager imported'; "
        "assert 'payment.payment_logic' not in sys.modules, 'payment_logic imported'; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "OK"


# ---------------------------------------------------------------------------
# parse_setup_shorthand tests
# ---------------------------------------------------------------------------


def test_parse_setup_shorthand_variants() -> None:
    guild = FakeGuild(
        1001,
        channels={111: FakeChannel(111), 222: FakeChannel(222)},
    )

    assert parse_setup_shorthand("!setup", guild) is None
    assert parse_setup_shorthand("!config", guild) is None
    assert parse_setup_shorthand("!setup <#111> <#222> -JPY", guild) == (111, 222, "JPY")
    assert parse_setup_shorthand("!setup 111", guild) == (111, 111, None)
    assert parse_setup_shorthand("!setup <#111> -usd", guild) == (111, 111, "USD")

    err_cur = parse_setup_shorthand("!setup 111 -XYZ", guild)
    assert isinstance(err_cur, str)
    assert "XYZ" in err_cur

    err_ch = parse_setup_shorthand("!setup notachannel", guild)
    assert isinstance(err_ch, str)

    err_missing_ch = parse_setup_shorthand("!setup <#999>", guild)
    assert isinstance(err_missing_ch, str)

    err_no_pay = parse_setup_shorthand("!setup -JPY", guild)
    assert isinstance(err_no_pay, str)


# ---------------------------------------------------------------------------
# handle_setup_command & SetupView tests
# ---------------------------------------------------------------------------


def test_handle_setup_command_shorthand_first_time_and_reconfigure() -> None:
    async def run() -> None:
        repo = FakeGuildRepo()
        worker = SyncWorker(repo=repo)
        worker.start()
        runtime = GuildRuntimeManager(firebase_mgr=repo, sync_worker=worker)
        try:
            ch_pay = FakeChannel(111)
            ch_log = FakeChannel(222)
            ch_new = FakeChannel(333)
            guild = FakeGuild(1001, channels={111: ch_pay, 222: ch_log, 333: ch_new})

            # First-time setup with JPY
            ctx1 = FakeContext("!setup <#111> <#222> -JPY", guild=guild, channel=ch_pay)
            await handle_setup_command(ctx1, runtime, repo)
            state = runtime.get_guild("1001")
            assert state.setup_complete is True
            assert state.active is True
            assert state.main_ledger is not None
            assert state.main_ledger.payment_channel_id == 111
            assert state.main_ledger.log_channel_id == 222
            assert state.main_ledger.base_currency == "JPY"
            assert len(repo.logs) == 1
            assert repo.logs[0]["ledger_id"] == "main"
            assert repo.logs[0]["ledger_name"] == "server"
            assert repo.logs[0]["type"] == "manage"

            # Reconfigure channels without currency flag keeps JPY
            ctx2 = FakeContext("!setup <#333>", guild=guild, channel=ch_pay)
            await handle_setup_command(ctx2, runtime, repo)
            assert state.main_ledger.payment_channel_id == 333
            assert state.main_ledger.log_channel_id == 333
            assert state.main_ledger.base_currency == "JPY"

            # Non-zero balance locks currency change
            state.main_ledger.replace_records({"jaga": 50.0, "larry": -50.0})
            ctx3 = FakeContext("!setup <#111> <#222> -USD", guild=guild, channel=ch_pay)
            await handle_setup_command(ctx3, runtime, repo)
            assert state.main_ledger.base_currency == "JPY"
            assert "non-zero" in (ctx3.sent[-1]["content"] or "").lower()
            # Failed reconfigure should not write a new manage log
            assert len(repo.logs) == 2

            # Bare !setup sends interactive SetupView
            ctx4 = FakeContext("!setup", guild=guild, channel=ch_pay)
            await handle_setup_command(ctx4, runtime, repo)
            assert isinstance(ctx4.sent[-1]["view"], SetupView)
            assert ctx4.sent[-1]["embed"] is not None
        finally:
            worker.stop()

    asyncio.run(run())


def test_setup_view_quick_add_sanitization_and_save() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime(
            users={"alice": "100", "bob": "200"},
            main_balances={"alice": 0.0, "bob": 0.0},
        )
        try:
            guild_state = runtime.get_guild("1001")
            ch_pay = FakeChannel(111)
            ch_log = FakeChannel(222)
            guild = FakeGuild(1001, channels={111: ch_pay, 222: ch_log})

            view = SetupView(
                owner_id=100,
                runtime_manager=runtime,
                firebase_mgr=repo,
                guild_state=guild_state,
                guild=guild,
            )

            # Verify 4 ActionRows (rows 0..3): ChannelSelect, ChannelSelect, UserSelect, 4 Buttons
            rows = {child.row for child in view.children}
            assert rows == {0, 1, 2, 3}
            assert any(isinstance(c, discord.ui.ChannelSelect) and c.row == 0 for c in view.children)
            assert any(isinstance(c, discord.ui.ChannelSelect) and c.row == 1 for c in view.children)
            assert any(isinstance(c, discord.ui.UserSelect) and c.row == 2 for c in view.children)
            row3_buttons = [c for c in view.children if isinstance(c, discord.ui.Button) and c.row == 3]
            assert len(row3_buttons) == 4

            # Simulate UserSelect picking:
            # 1) Already linked Discord ID "100" -> MUST be skipped
            # 2) New user whose display_name collides with existing "alice" -> "alice_2"
            # 3) Another new user also named "Alice" in same batch -> "alice_3"
            # 4) Emoji-only display_name with ASCII username "Charlie" -> "charlie"
            # 5) Emoji-only display_name AND emoji-only name -> "user_9876"
            selected = [
                SimpleNamespace(id=100, display_name="Already Linked", name="linked"),
                SimpleNamespace(id=301, display_name="Alice", name="a1"),
                SimpleNamespace(id=302, display_name="Alice!", name="a2"),
                SimpleNamespace(id=303, display_name="🎉🔥", name="Charlie"),
                SimpleNamespace(id=99999876, display_name="🎉", name="✨"),
            ]
            user_select = next(c for c in view.children if isinstance(c, discord.ui.UserSelect))
            user_select._values = selected
            await user_select.callback(FakeInteraction(user_id=100, channel=ch_pay))

            save_btn = next(c for c in row3_buttons if c.label == "Save")
            save_interaction = FakeInteraction(user_id=100, channel=ch_pay)
            await save_btn.callback(save_interaction)

            assert view.saved is True
            updated = runtime.get_guild("1001")
            # Already linked ID 100 was skipped (still "alice", no duplicate)
            assert updated.users["alice"] == "100"
            assert updated.users["alice_2"] == "301"
            assert updated.users["alice_3"] == "302"
            assert updated.users["charlie"] == "303"
            assert updated.users["user_9876"] == "99999876"
            assert "already_linked" not in updated.users
            assert repo.logs[-1]["ledger_id"] == "main"
            assert repo.logs[-1]["ledger_name"] == "server"
        finally:
            runtime.stop_worker()

    asyncio.run(run())


def test_setup_view_currency_locked_and_base_currency_modal() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime(
            users={"alice": "100", "bob": "200"},
            main_balances={"alice": 10.0, "bob": -10.0},
            base_currency="HKD",
        )
        try:
            guild_state = runtime.get_guild("1001")
            guild = FakeGuild(1001, channels={111: FakeChannel(111), 222: FakeChannel(222)})
            view = SetupView(100, runtime, repo, guild_state, guild=guild)
            cur_btn = next(
                c
                for c in view.children
                if isinstance(c, discord.ui.Button) and c.label == "Base Currency"
            )
            inter = FakeInteraction(user_id=100)
            await cur_btn.callback(inter)
            assert inter.response.modals == []
            assert inter.response.messages
            assert inter.response.messages[0].get("ephemeral") is True

            # Modal itself rejects invalid currency and accepts valid currency
            modal_bad = BaseCurrencyModal("HKD", locked=False)
            modal_bad.currency_input._value = "ZZZ"
            inter_bad = FakeInteraction(user_id=100)
            await modal_bad.on_submit(inter_bad)
            assert modal_bad.submitted is False
            assert inter_bad.response.messages[0].get("ephemeral") is True

            modal_ok = BaseCurrencyModal("HKD", locked=False)
            modal_ok.currency_input._value = "jpy"
            inter_ok = FakeInteraction(user_id=100)
            await modal_ok.on_submit(inter_ok)
            assert modal_ok.submitted is True
            assert modal_ok.currency == "JPY"
        finally:
            runtime.stop_worker()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# handle_groups_command tests
# ---------------------------------------------------------------------------


def test_handle_groups_command_unlinked_blocked_and_lists_only_caller_groups() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime(
            groups={
                "g-japan": {
                    "name": "japan",
                    "isMain": False,
                    "baseCurrency": "JPY",
                    "paymentChannelId": 301,
                    "logChannelId": 302,
                    "balances": {"jaga": 500.0, "larry": -500.0},
                    "createdBy": "jaga",
                    "createdAt": TS,
                    "updatedAt": TS,
                },
                "g-secret": {
                    "name": "secret",
                    "isMain": False,
                    "baseCurrency": "USD",
                    "paymentChannelId": 401,
                    "logChannelId": None,
                    "balances": {"tom": 0.0, "ryan": 0.0},
                    "createdBy": "tom",
                    "createdAt": TS,
                    "updatedAt": TS,
                },
            }
        )
        try:
            ch_pay = FakeChannel(111)
            guild = FakeGuild(1001, channels={111: ch_pay})

            # Unlinked caller (Discord ID 999) is blocked
            ctx_unlinked = FakeContext("!groups", guild=guild, channel=ch_pay, author_id=999)
            await handle_groups_command(ctx_unlinked, runtime, repo)
            msg = ctx_unlinked.sent[-1]["content"]
            assert "not linked" in msg.lower()
            assert "<#111>" in msg
            assert "japan" not in msg
            assert "secret" not in msg
            assert repo.logs == []

            # Linked caller "jaga" (ID 100) sees japan (with balance & channels) but NOT secret
            ctx_jaga = FakeContext("!groups", guild=guild, channel=ch_pay, author_id=100)
            await handle_groups_command(ctx_jaga, runtime, repo)
            msg_jaga = ctx_jaga.sent[-1]["content"]
            assert "japan" in msg_jaga
            assert "JPY" in msg_jaga
            assert "<#301>" in msg_jaga
            assert "<#302>" in msg_jaga
            assert "500" in msg_jaga
            assert "secret" not in msg_jaga
            assert len(repo.logs) == 1
            assert repo.logs[0]["ledger_id"] == "main"
            assert repo.logs[0]["ledger_name"] == "server"
            assert repo.logs[0]["type"] == "read"
        finally:
            runtime.stop_worker()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# handle_group_command full lifecycle + Review Focus #2 tests
# ---------------------------------------------------------------------------


def test_handle_group_command_text_subcommands_and_review_focus_2_logging() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime()
        try:
            ch_pay = FakeChannel(111)
            ch_log = FakeChannel(222)
            ch_grp_pay = FakeChannel(301)
            ch_grp_log = FakeChannel(302)
            guild = FakeGuild(
                1001,
                channels={111: ch_pay, 222: ch_log, 301: ch_grp_pay, 302: ch_grp_log},
            )
            bot = FakeBot(channels={111: ch_pay, 222: ch_log, 301: ch_grp_pay, 302: ch_grp_log})

            # 1. create japan larry -JPY (omits creator "jaga", must auto-include creator)
            ctx_create = FakeContext(
                "!group create japan larry -JPY",
                guild=guild,
                channel=ch_pay,
                author_id=100,
                author_name="jaga_dc",
            )
            await handle_group_command(bot, ctx_create, runtime, repo)
            state = runtime.get_guild("1001")
            group = state.get_group_by_name("japan")
            assert group is not None
            group_id = group.ledger_id
            assert set(group.users) == {"jaga", "larry"}
            assert group.base_currency == "JPY"
            assert len(ch_log.sent) == 1  # audit notice in main log channel
            assert repo.logs[-1]["ledger_id"] == group_id
            assert repo.logs[-1]["ledger_name"] == "japan"
            assert repo.logs[-1]["type"] == "manage"

            # 2. info japan
            ctx_info = FakeContext("!group info japan", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_info, runtime, repo)
            info_text = ctx_info.sent[-1]["content"]
            assert "japan" in info_text
            assert "JPY" in info_text
            assert "jaga" in info_text and "larry" in info_text
            assert repo.logs[-1]["ledger_id"] == group_id
            assert repo.logs[-1]["ledger_name"] == "japan"
            assert repo.logs[-1]["type"] == "read"

            # 3. add japan tom,ryan
            ctx_add = FakeContext("!group add japan tom,ryan", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_add, runtime, repo)
            assert set(group.users) == {"jaga", "larry", "tom", "ryan"}
            assert repo.logs[-1]["ledger_id"] == group_id
            assert repo.logs[-1]["ledger_name"] == "japan"

            # 4. remove blocks when non-zero balance, succeeds when $0
            group.replace_records({"jaga": 100.0, "larry": -100.0, "tom": 0.0, "ryan": 0.0})
            logs_before = len(repo.logs)
            ctx_rem_fail = FakeContext("!group remove japan larry", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_rem_fail, runtime, repo)
            assert group.has_member("larry")
            assert "non-zero" in ctx_rem_fail.sent[-1]["content"].lower()
            assert len(repo.logs) == logs_before

            ctx_rem_ok = FakeContext("!group remove japan ryan", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_rem_ok, runtime, repo)
            assert not group.has_member("ryan")
            assert repo.logs[-1]["ledger_id"] == group_id
            assert repo.logs[-1]["ledger_name"] == "japan"

            # 5. currency blocks when non-zero balance, succeeds when all zero
            logs_before = len(repo.logs)
            ctx_cur_fail = FakeContext("!group currency japan USD", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_cur_fail, runtime, repo)
            assert group.base_currency == "JPY"
            assert "non-zero" in ctx_cur_fail.sent[-1]["content"].lower()
            assert len(repo.logs) == logs_before

            group.replace_records({"jaga": 0.0, "larry": 0.0, "tom": 0.0})
            ctx_cur_ok = FakeContext("!group currency japan USD", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_cur_ok, runtime, repo)
            assert group.base_currency == "USD"
            assert repo.logs[-1]["ledger_id"] == group_id
            assert repo.logs[-1]["ledger_name"] == "japan"

            # 6. rename preserves immutable ledger_id
            ctx_ren = FakeContext("!group rename japan tokyo", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_ren, runtime, repo)
            assert state.get_group_by_name("tokyo") is group
            assert group.ledger_id == group_id
            assert repo.logs[-1]["ledger_id"] == group_id
            assert repo.logs[-1]["ledger_name"] == "tokyo"

            # 7. channel payment & log set + clear
            ctx_ch_pay = FakeContext("!group channel tokyo payment <#301>", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_ch_pay, runtime, repo)
            assert group.payment_channel_id == 301
            assert repo.logs[-1]["ledger_id"] == group_id

            ctx_ch_log = FakeContext("!group channel tokyo log <#302>", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_ch_log, runtime, repo)
            assert group.log_channel_id == 302
            assert len(ch_grp_log.sent) >= 1  # audit notice routed to group log channel
            assert repo.logs[-1]["ledger_id"] == group_id

            ctx_ch_pay_clr = FakeContext("!group channel tokyo payment clear", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_ch_pay_clr, runtime, repo)
            assert group.payment_channel_id is None
            assert repo.logs[-1]["ledger_id"] == group_id

            ctx_ch_log_clr = FakeContext("!group channel tokyo log clear", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_ch_log_clr, runtime, repo)
            assert group.log_channel_id is None
            assert repo.logs[-1]["ledger_id"] == group_id

            # 8. leave / quit: blocks non-zero, succeeds at $0, blocks last member
            group.replace_records({"jaga": 20.0, "larry": -20.0, "tom": 0.0})
            ctx_leave_fail = FakeContext("!group leave tokyo", guild=guild, channel=ch_pay, author_id=200)
            await handle_group_command(bot, ctx_leave_fail, runtime, repo)
            assert group.has_member("larry")
            assert "non-zero" in ctx_leave_fail.sent[-1]["content"].lower()

            # tom leaves at $0 via alias !group quit
            ctx_quit_ok = FakeContext("!group quit tokyo", guild=guild, channel=ch_pay, author_id=300)
            await handle_group_command(bot, ctx_quit_ok, runtime, repo)
            assert not group.has_member("tom")
            assert repo.logs[-1]["ledger_id"] == group_id
            assert repo.logs[-1]["ledger_name"] == "tokyo"

            # delete blocks when non-zero
            ctx_del_fail = FakeContext("!group delete tokyo", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_del_fail, runtime, repo)
            assert state.get_group_by_name("tokyo") is not None
            assert "non-zero" in ctx_del_fail.sent[-1]["content"].lower()

            # settle to $0, larry leaves, jaga cannot leave as last member
            group.replace_records({"jaga": 0.0, "larry": 0.0})
            ctx_larry_leave = FakeContext("!group leave tokyo", guild=guild, channel=ch_pay, author_id=200)
            await handle_group_command(bot, ctx_larry_leave, runtime, repo)
            assert group.users == ["jaga"]

            ctx_last_leave = FakeContext("!group leave tokyo", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_last_leave, runtime, repo)
            assert group.users == ["jaga"]
            assert "last remaining member" in ctx_last_leave.sent[-1]["content"].lower()

            # Rename back to "japan" before delete to verify delete snapshot ledger_name == "japan"
            ctx_ren_back = FakeContext("!group rename tokyo japan", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_ren_back, runtime, repo)

            # 9. delete succeeds when all zero and logs under immutable group_id + snapshot name "japan"
            ctx_del_ok = FakeContext("!group delete japan", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_del_ok, runtime, repo)
            assert state.get_group_by_name("japan") is None
            assert state.get_ledger(group_id) is None
            assert repo.logs[-1]["ledger_id"] == group_id
            assert repo.logs[-1]["ledger_name"] == "japan"
            assert repo.logs[-1]["type"] == "manage"

            # Review Focus #2: NOT A SINGLE group-scoped log leaked into ledger_id == "main"
            assert len(repo.logs) > 0
            assert all(entry["ledger_id"] == group_id for entry in repo.logs)
            assert all(entry["ledger_id"] != "main" for entry in repo.logs)
        finally:
            runtime.stop_worker()

    asyncio.run(run())


def test_non_member_blocked_for_all_group_subcommands() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime(
            groups={
                "g-japan": {
                    "name": "japan",
                    "isMain": False,
                    "baseCurrency": "JPY",
                    "paymentChannelId": None,
                    "logChannelId": None,
                    "balances": {"jaga": 0.0, "larry": 0.0},
                    "createdBy": "jaga",
                    "createdAt": TS,
                    "updatedAt": TS,
                }
            }
        )
        try:
            ch_pay = FakeChannel(111)
            ch_log = FakeChannel(222)
            guild = FakeGuild(1001, channels={111: ch_pay, 222: ch_log})
            bot = FakeBot(channels={111: ch_pay, 222: ch_log})

            # outsider has discord_id=500, NOT in japan
            commands = [
                "!group info japan",
                "!group edit japan",
                "!group add japan tom",
                "!group remove japan larry",
                "!group rename japan hacked",
                "!group currency japan USD",
                "!group channel japan payment <#111>",
                "!group leave japan",
                "!group quit japan",
                "!group delete japan",
            ]
            for cmd in commands:
                ctx = FakeContext(cmd, guild=guild, channel=ch_pay, author_id=500, author_name="outsider")
                await handle_group_command(bot, ctx, runtime, repo)
                assert ctx.sent[-1]["content"] == "You are not a member of group 'japan'."

            state = runtime.get_guild("1001")
            group = state.get_group_by_name("japan")
            assert group is not None
            assert group.name == "japan"
            assert group.base_currency == "JPY"
            assert set(group.users) == {"jaga", "larry"}
            assert group.payment_channel_id is None
            assert repo.logs == []
            assert ch_log.sent == []
        finally:
            runtime.stop_worker()

    asyncio.run(run())


def test_audit_notice_failure_does_not_rollback_group_mutation() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime()
        try:
            ch_pay = FakeChannel(111)
            ch_log_broken = FakeChannel(222, fail_send=True)
            guild = FakeGuild(1001, channels={111: ch_pay, 222: ch_log_broken})
            bot = FakeBot(channels={111: ch_pay, 222: ch_log_broken})

            ctx = FakeContext("!group create japan jaga,larry -JPY", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx, runtime, repo)

            state = runtime.get_guild("1001")
            group = state.get_group_by_name("japan")
            assert group is not None
            assert "created group 'japan'" in ctx.sent[-1]["content"].lower()
            assert repo.logs[-1]["ledger_id"] == group.ledger_id
        finally:
            runtime.stop_worker()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# GroupCreateView, GroupEditView (>25 users overflow & interactive flows), GroupMetaModal
# ---------------------------------------------------------------------------


def test_group_views_handle_26_users_overflow_cleanly() -> None:
    async def run() -> None:
        users_26 = {f"u{i:02d}": str(1000 + i) for i in range(26)}
        repo, runtime = _make_seeded_runtime(
            users=users_26,
            groups={
                "g-japan": {
                    "name": "japan",
                    "isMain": False,
                    "baseCurrency": "JPY",
                    "paymentChannelId": None,
                    "logChannelId": None,
                    "balances": {"u00": 0.0, "u01": 0.0},
                    "createdBy": "u00",
                    "createdAt": TS,
                    "updatedAt": TS,
                }
            },
        )
        try:
            state = runtime.get_guild("1001")
            group = state.get_group_by_name("japan")
            assert group is not None

            # GroupCreateView with 26 users omits member Select & gives text guidance
            create_view = GroupCreateView(
                owner_id=1000,
                creator_username="u00",
                guild_state=state,
                runtime_manager=runtime,
                existing_users=sorted(state.users.keys()),
            )
            assert not any(
                isinstance(c, discord.ui.Select) and not isinstance(c, (discord.ui.ChannelSelect, discord.ui.UserSelect))
                for c in create_view.children
            )
            create_desc = create_view.embed.description or ""
            assert "!group create" in create_desc
            assert "!group add" in create_desc

            # GroupEditView with 26 users omits member Select & gives text guidance
            edit_view = GroupEditView(
                owner_id=1000,
                group=group,
                guild_state=state,
                runtime_manager=runtime,
            )
            assert not any(
                isinstance(c, discord.ui.Select) and not isinstance(c, (discord.ui.ChannelSelect, discord.ui.UserSelect))
                for c in edit_view.children
            )
            edit_desc = edit_view.embed.description or ""
            assert "!group add" in edit_desc
            assert "!group remove" in edit_desc
        finally:
            runtime.stop_worker()

    asyncio.run(run())


def test_group_create_and_edit_views_interactive_flows_and_logging() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime()
        try:
            state = runtime.get_guild("1001")
            ch_pay = FakeChannel(111)
            ch_log = FakeChannel(222)
            ch_grp_log = FakeChannel(302)
            guild = FakeGuild(1001, channels={111: ch_pay, 222: ch_log, 302: ch_grp_log})
            bot = FakeBot(channels={111: ch_pay, 222: ch_log, 302: ch_grp_log})

            # Interactive !group create (no args) opens GroupCreateView
            ctx_open_create = FakeContext("!group create", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_open_create, runtime, repo)
            create_view = ctx_open_create.sent[-1]["view"]
            assert isinstance(create_view, GroupCreateView)
            assert any(
                isinstance(c, discord.ui.Select) and not isinstance(c, (discord.ui.ChannelSelect, discord.ui.UserSelect)) and c.row == 0
                for c in create_view.children
            )

            # Set group name/currency via modal simulation & pick members
            member_select = next(
                c
                for c in create_view.children
                if isinstance(c, discord.ui.Select)
                and not isinstance(c, (discord.ui.ChannelSelect, discord.ui.UserSelect))
            )
            member_select._values = ["larry"]
            await member_select.callback(FakeInteraction(user_id=100, channel=ch_pay))

            create_view.group_name = "kyoto"
            create_view.base_currency = "JPY"
            create_view.update_embed()

            create_btn = next(
                c for c in create_view.children if isinstance(c, discord.ui.Button) and c.label == "Create"
            )
            await create_btn.callback(FakeInteraction(user_id=100, channel=ch_pay))

            group = state.get_group_by_name("kyoto")
            assert group is not None
            assert set(group.users) == {"jaga", "larry"}  # creator auto-included
            assert group.base_currency == "JPY"
            assert repo.logs[-1]["ledger_id"] == group.ledger_id
            assert repo.logs[-1]["ledger_name"] == "kyoto"

            # Interactive !group edit kyoto opens GroupEditView
            ctx_open_edit = FakeContext("!group edit kyoto", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_open_edit, runtime, repo)
            edit_view = ctx_open_edit.sent[-1]["view"]
            assert isinstance(edit_view, GroupEditView)

            edit_member_select = next(
                c
                for c in edit_view.children
                if isinstance(c, discord.ui.Select)
                and not isinstance(c, (discord.ui.ChannelSelect, discord.ui.UserSelect))
            )
            # Pre-selected options match current members
            defaults = {opt.value for opt in edit_member_select.options if opt.default}
            assert defaults == {"jaga", "larry"}

            # Add tom & link log channel 302, then click Save
            edit_member_select._values = ["jaga", "larry", "tom"]
            await edit_member_select.callback(FakeInteraction(user_id=100, channel=ch_pay))
            log_select = next(
                c for c in edit_view.children if isinstance(c, discord.ui.ChannelSelect) and c.row == 2
            )
            log_select._values = [SimpleNamespace(id=302)]
            await log_select.callback(FakeInteraction(user_id=100, channel=ch_pay))

            save_btn = next(
                c for c in edit_view.children if isinstance(c, discord.ui.Button) and c.label == "Save"
            )
            await save_btn.callback(FakeInteraction(user_id=100, channel=ch_pay))

            assert edit_view.saved is True
            assert set(group.users) == {"jaga", "larry", "tom"}
            assert group.log_channel_id == 302
            assert repo.logs[-1]["ledger_id"] == group.ledger_id
            assert repo.logs[-1]["ledger_name"] == "kyoto"
            assert len(ch_grp_log.sent) == 1

            # GroupMetaModal defaults currency when blank and enforces currency_locked
            modal_default = GroupMetaModal(name="", currency="EUR", currency_locked=False)
            modal_default.name_input._value = "osaka"
            modal_default.currency_input._value = ""
            await modal_default.on_submit(FakeInteraction(user_id=100))
            assert modal_default.submitted is True
            assert modal_default.group_name == "osaka"
            assert modal_default.currency == "EUR"

            modal_locked = GroupMetaModal(name="kyoto", currency="JPY", currency_locked=True)
            modal_locked.name_input._value = "kyoto"
            modal_locked.currency_input._value = "USD"
            inter_locked = FakeInteraction(user_id=100)
            await modal_locked.on_submit(inter_locked)
            assert modal_locked.submitted is False
            assert inter_locked.response.messages[0].get("ephemeral") is True
        finally:
            runtime.stop_worker()

    asyncio.run(run())


def test_setup_and_group_views_buttons_and_interaction_check() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime(
            groups={
                "g-japan": {
                    "name": "japan",
                    "isMain": False,
                    "baseCurrency": "JPY",
                    "paymentChannelId": 301,
                    "logChannelId": 302,
                    "balances": {"jaga": 0.0, "larry": 0.0},
                    "createdBy": "jaga",
                    "createdAt": TS,
                    "updatedAt": TS,
                }
            }
        )
        try:
            state = runtime.get_guild("1001")
            ch_pay = FakeChannel(111)
            ch_log = FakeChannel(222)
            guild = FakeGuild(1001, channels={111: ch_pay, 222: ch_log})
            bot = FakeBot(channels={111: ch_pay, 222: ch_log})

            # SetupView: non-owner rejected, Same as Payment Ch resets log channel, Cancel disables view
            setup_view = SetupView(100, runtime, repo, state, guild=guild)
            other_inter = FakeInteraction(user_id=999, channel=ch_pay)
            assert await setup_view.interaction_check(other_inter) is False
            assert other_inter.response.messages[0].get("ephemeral") is True

            same_btn = next(
                c for c in setup_view.children if isinstance(c, discord.ui.Button) and c.label == "Same as Payment Ch"
            )
            await same_btn.callback(FakeInteraction(user_id=100, channel=ch_pay))
            assert setup_view.log_channel_id == 111
            if hasattr(setup_view.log_select, "default_values"):
                assert [d.id for d in setup_view.log_select.default_values] == [111]

            cancel_btn = next(
                c for c in setup_view.children if isinstance(c, discord.ui.Button) and c.label == "Cancel"
            )
            await cancel_btn.callback(FakeInteraction(user_id=100, channel=ch_pay))
            assert setup_view.cancelled is True
            assert all(c.disabled for c in setup_view.children)

            # GroupEditView: Clear Channels clears both selects & saves cleanly
            group = state.get_group_by_name("japan")
            assert group is not None
            edit_view = GroupEditView(
                100, group, state, runtime, firebase_mgr=repo, bot=bot
            )
            clear_btn = next(
                c for c in edit_view.children if isinstance(c, discord.ui.Button) and c.label == "Clear Channels"
            )
            await clear_btn.callback(FakeInteraction(user_id=100, channel=ch_pay))
            assert edit_view.payment_channel_id is None
            assert edit_view.log_channel_id is None
            if hasattr(edit_view.payment_select, "default_values"):
                assert edit_view.payment_select.default_values == []
                assert edit_view.log_select.default_values == []

            save_btn = next(
                c for c in edit_view.children if isinstance(c, discord.ui.Button) and c.label == "Save"
            )
            await save_btn.callback(FakeInteraction(user_id=100, channel=ch_pay))
            assert group.payment_channel_id is None
            assert group.log_channel_id is None

            # Bare !group and !group list both delegate to handle_groups_command
            ctx_bare = FakeContext("!group", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_bare, runtime, repo)
            assert "japan" in ctx_bare.sent[-1]["content"]
            assert repo.logs[-1]["ledger_id"] == "main"

            ctx_list = FakeContext("!group list", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_list, runtime, repo)
            assert "japan" in ctx_list.sent[-1]["content"]
            assert repo.logs[-1]["ledger_id"] == "main"
        finally:
            runtime.stop_worker()

    asyncio.run(run())


def test_group_edit_view_26_users_preserves_members_on_save() -> None:
    async def run() -> None:
        users_26 = {f"u{i:02d}": str(1000 + i) for i in range(26)}
        repo, runtime = _make_seeded_runtime(
            users=users_26,
            groups={
                "g-japan": {
                    "name": "japan",
                    "isMain": False,
                    "baseCurrency": "JPY",
                    "paymentChannelId": None,
                    "logChannelId": None,
                    "balances": {"u00": 0.0, "u01": 0.0, "u02": 0.0},
                    "createdBy": "u00",
                    "createdAt": TS,
                    "updatedAt": TS,
                }
            },
        )
        try:
            state = runtime.get_guild("1001")
            group = state.get_group_by_name("japan")
            assert group is not None
            edit_view = GroupEditView(
                1000, group, state, runtime, firebase_mgr=repo
            )
            edit_view.group_name = "hokkaido"
            save_btn = next(
                c for c in edit_view.children if isinstance(c, discord.ui.Button) and c.label == "Save"
            )
            await save_btn.callback(FakeInteraction(user_id=1000))
            assert edit_view.saved is True
            assert group.name == "hokkaido"
            assert set(group.users) == {"u00", "u01", "u02"}
            assert repo.logs[-1]["ledger_id"] == "g-japan"
            assert repo.logs[-1]["ledger_name"] == "hokkaido"
        finally:
            runtime.stop_worker()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Fix Round 1: defer-before-I/O, re-entrancy guard, edit fault isolation, followup retry
# ---------------------------------------------------------------------------


def test_submit_buttons_defer_before_blocking_runtime_calls() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime()
        try:
            state = runtime.get_guild("1001")
            ch_pay = FakeChannel(111)
            ch_log = FakeChannel(222)
            guild = FakeGuild(1001, channels={111: ch_pay, 222: ch_log})
            bot = FakeBot(channels={111: ch_pay, 222: ch_log})

            # 1. SetupView._SaveSetupButton
            setup_order: list[str] = []
            orig_save = runtime.save_setup

            def tracked_save(*args: Any, **kwargs: Any) -> Any:
                setup_order.append("save_setup")
                return orig_save(*args, **kwargs)

            runtime.save_setup = tracked_save  # type: ignore[method-assign]
            setup_view = SetupView(100, runtime, repo, state, guild=guild)
            setup_save_btn = next(
                c for c in setup_view.children if isinstance(c, discord.ui.Button) and c.label == "Save"
            )
            await setup_save_btn.callback(
                FakeInteraction(user_id=100, channel=ch_pay, on_defer=lambda: setup_order.append("defer"))
            )
            assert setup_order == ["defer", "save_setup"]

            # 2. GroupCreateView._CreateGroupSubmitButton
            create_order: list[str] = []
            orig_create = runtime.create_group

            def tracked_create(*args: Any, **kwargs: Any) -> Any:
                create_order.append("create_group")
                return orig_create(*args, **kwargs)

            runtime.create_group = tracked_create  # type: ignore[method-assign]
            create_view = GroupCreateView(
                100,
                "jaga",
                state,
                runtime,
                existing_users=sorted(state.users.keys()),
                firebase_mgr=repo,
                bot=bot,
            )
            create_view.group_name = "kyoto"
            create_view.update_embed()
            create_btn = next(
                c for c in create_view.children if isinstance(c, discord.ui.Button) and c.label == "Create"
            )
            await create_btn.callback(
                FakeInteraction(user_id=100, channel=ch_pay, on_defer=lambda: create_order.append("defer"))
            )
            assert create_order == ["defer", "create_group"]

            # 3. GroupEditView._SaveGroupEditButton
            group = state.get_group_by_name("kyoto")
            assert group is not None
            edit_order: list[str] = []
            orig_edit = runtime.edit_group

            def tracked_edit(*args: Any, **kwargs: Any) -> Any:
                edit_order.append("edit_group")
                return orig_edit(*args, **kwargs)

            runtime.edit_group = tracked_edit  # type: ignore[method-assign]
            edit_view = GroupEditView(100, group, state, runtime, firebase_mgr=repo, bot=bot)
            edit_view.group_name = "osaka"
            edit_save_btn = next(
                c for c in edit_view.children if isinstance(c, discord.ui.Button) and c.label == "Save"
            )
            await edit_save_btn.callback(
                FakeInteraction(user_id=100, channel=ch_pay, on_defer=lambda: edit_order.append("defer"))
            )
            assert edit_order == ["defer", "edit_group"]
        finally:
            runtime.stop_worker()

    asyncio.run(run())


def test_submit_buttons_ignore_reentrant_double_clicks() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime()
        try:
            state = runtime.get_guild("1001")
            ch_pay = FakeChannel(111)
            ch_log = FakeChannel(222)
            guild = FakeGuild(1001, channels={111: ch_pay, 222: ch_log})
            bot = FakeBot(channels={111: ch_pay, 222: ch_log})

            # 1. SetupView Save double-click while in flight
            setup_entered = threading.Event()
            setup_release = threading.Event()
            setup_calls = 0
            orig_save = runtime.save_setup

            def slow_save(*args: Any, **kwargs: Any) -> Any:
                nonlocal setup_calls
                setup_calls += 1
                setup_entered.set()
                setup_release.wait(timeout=5.0)
                return orig_save(*args, **kwargs)

            runtime.save_setup = slow_save  # type: ignore[method-assign]
            setup_view = SetupView(100, runtime, repo, state, guild=guild)
            setup_btn = next(
                c for c in setup_view.children if isinstance(c, discord.ui.Button) and c.label == "Save"
            )
            t1 = asyncio.create_task(setup_btn.callback(FakeInteraction(user_id=100, channel=ch_pay)))
            await asyncio.to_thread(setup_entered.wait, 5.0)
            dup_inter = FakeInteraction(user_id=100, channel=ch_pay)
            await setup_btn.callback(dup_inter)
            assert dup_inter.response.deferred is True
            setup_release.set()
            await t1
            assert setup_calls == 1
            assert setup_view.saved is True

            # 2. GroupCreateView Create double-click while in flight
            create_entered = threading.Event()
            create_release = threading.Event()
            create_calls = 0
            orig_create = runtime.create_group

            def slow_create(*args: Any, **kwargs: Any) -> Any:
                nonlocal create_calls
                create_calls += 1
                create_entered.set()
                create_release.wait(timeout=5.0)
                return orig_create(*args, **kwargs)

            runtime.create_group = slow_create  # type: ignore[method-assign]
            create_view = GroupCreateView(
                100,
                "jaga",
                state,
                runtime,
                existing_users=sorted(state.users.keys()),
                firebase_mgr=repo,
                bot=bot,
            )
            create_view.group_name = "kyoto"
            create_view.update_embed()
            create_btn = next(
                c for c in create_view.children if isinstance(c, discord.ui.Button) and c.label == "Create"
            )
            t2 = asyncio.create_task(create_btn.callback(FakeInteraction(user_id=100, channel=ch_pay)))
            await asyncio.to_thread(create_entered.wait, 5.0)
            dup_create = FakeInteraction(user_id=100, channel=ch_pay)
            await create_btn.callback(dup_create)
            assert dup_create.response.deferred is True
            create_release.set()
            await t2
            assert create_calls == 1
            assert create_view.created is True

            # 3. GroupEditView Save double-click while in flight
            group = state.get_group_by_name("kyoto")
            assert group is not None
            edit_entered = threading.Event()
            edit_release = threading.Event()
            edit_calls = 0
            orig_edit = runtime.edit_group

            def slow_edit(*args: Any, **kwargs: Any) -> Any:
                nonlocal edit_calls
                edit_calls += 1
                edit_entered.set()
                edit_release.wait(timeout=5.0)
                return orig_edit(*args, **kwargs)

            runtime.edit_group = slow_edit  # type: ignore[method-assign]
            edit_view = GroupEditView(100, group, state, runtime, firebase_mgr=repo, bot=bot)
            edit_view.group_name = "osaka"
            edit_btn = next(
                c for c in edit_view.children if isinstance(c, discord.ui.Button) and c.label == "Save"
            )
            t3 = asyncio.create_task(edit_btn.callback(FakeInteraction(user_id=100, channel=ch_pay)))
            await asyncio.to_thread(edit_entered.wait, 5.0)
            dup_edit = FakeInteraction(user_id=100, channel=ch_pay)
            await edit_btn.callback(dup_edit)
            assert dup_edit.response.deferred is True
            edit_release.set()
            await t3
            assert edit_calls == 1
            assert edit_view.saved is True
        finally:
            runtime.stop_worker()

    asyncio.run(run())


def test_submit_buttons_complete_stop_logging_and_audit_when_message_edit_fails() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime()
        try:
            state = runtime.get_guild("1001")
            ch_pay = FakeChannel(111)
            ch_log = FakeChannel(222)
            guild = FakeGuild(1001, channels={111: ch_pay, 222: ch_log})
            bot = FakeBot(channels={111: ch_pay, 222: ch_log})

            # 1. SetupView with failing message.edit
            setup_view = SetupView(100, runtime, repo, state, guild=guild)
            setup_btn = next(
                c for c in setup_view.children if isinstance(c, discord.ui.Button) and c.label == "Save"
            )
            await setup_btn.callback(
                FakeInteraction(
                    user_id=100,
                    channel=ch_pay,
                    message=FakeMessage("", channel=ch_pay, fail_edit=True),
                )
            )
            assert setup_view.saved is True
            assert setup_view.is_finished() is True
            assert repo.logs[-1]["ledger_id"] == "main"
            assert repo.logs[-1]["ledger_name"] == "server"

            # 2. GroupCreateView with failing message.edit
            create_view = GroupCreateView(
                100,
                "jaga",
                state,
                runtime,
                existing_users=sorted(state.users.keys()),
                firebase_mgr=repo,
                bot=bot,
            )
            create_view.group_name = "kyoto"
            create_view.update_embed()
            create_btn = next(
                c for c in create_view.children if isinstance(c, discord.ui.Button) and c.label == "Create"
            )
            await create_btn.callback(
                FakeInteraction(
                    user_id=100,
                    channel=ch_pay,
                    message=FakeMessage("", channel=ch_pay, fail_edit=True),
                )
            )
            group = state.get_group_by_name("kyoto")
            assert group is not None
            assert create_view.created is True
            assert create_view.is_finished() is True
            assert repo.logs[-1]["ledger_id"] == group.ledger_id
            assert repo.logs[-1]["ledger_name"] == "kyoto"
            assert len(ch_log.sent) == 1

            # 3. GroupEditView with failing message.edit
            edit_view = GroupEditView(100, group, state, runtime, firebase_mgr=repo, bot=bot)
            edit_view.group_name = "osaka"
            edit_btn = next(
                c for c in edit_view.children if isinstance(c, discord.ui.Button) and c.label == "Save"
            )
            await edit_btn.callback(
                FakeInteraction(
                    user_id=100,
                    channel=ch_pay,
                    message=FakeMessage("", channel=ch_pay, fail_edit=True),
                )
            )
            assert edit_view.saved is True
            assert edit_view.is_finished() is True
            assert group.name == "osaka"
            assert repo.logs[-1]["ledger_id"] == group.ledger_id
            assert repo.logs[-1]["ledger_name"] == "osaka"
            assert len(ch_log.sent) == 2
        finally:
            runtime.stop_worker()

    asyncio.run(run())


def test_submit_buttons_failure_sends_ephemeral_followup_and_allows_retry() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime(
            main_balances={"jaga": 50.0, "larry": -50.0, "tom": 0.0, "ryan": 0.0, "outsider": 0.0},
            groups={
                "g-japan": {
                    "name": "japan",
                    "isMain": False,
                    "baseCurrency": "JPY",
                    "paymentChannelId": None,
                    "logChannelId": None,
                    "balances": {"jaga": 100.0, "larry": -100.0},
                    "createdBy": "jaga",
                    "createdAt": TS,
                    "updatedAt": TS,
                }
            },
        )
        try:
            state = runtime.get_guild("1001")
            ch_pay = FakeChannel(111)
            ch_log = FakeChannel(222)
            guild = FakeGuild(1001, channels={111: ch_pay, 222: ch_log})
            bot = FakeBot(channels={111: ch_pay, 222: ch_log})

            # 1. SetupView failure (currency change while non-zero balance) -> followup error -> retry succeeds
            setup_view = SetupView(100, runtime, repo, state, guild=guild)
            setup_view.base_currency = "USD"
            setup_btn = next(
                c for c in setup_view.children if isinstance(c, discord.ui.Button) and c.label == "Save"
            )
            inter_fail = FakeInteraction(user_id=100, channel=ch_pay)
            await setup_btn.callback(inter_fail)
            assert inter_fail.response.deferred is True
            assert len(inter_fail.followup.messages) == 1
            assert inter_fail.followup.messages[0].get("ephemeral") is True
            assert "non-zero" in (inter_fail.followup.messages[0]["content"] or "").lower()
            assert setup_view._submitting is False
            assert setup_view.saved is False
            assert setup_view.is_finished() is False

            # Fix currency back to HKD and retry
            setup_view.base_currency = "HKD"
            inter_retry = FakeInteraction(user_id=100, channel=ch_pay)
            await setup_btn.callback(inter_retry)
            assert setup_view.saved is True
            assert setup_view.is_finished() is True

            # 2. GroupCreateView failure (duplicate name "japan") -> followup error -> retry succeeds
            create_view = GroupCreateView(
                100,
                "jaga",
                state,
                runtime,
                existing_users=sorted(state.users.keys()),
                firebase_mgr=repo,
                bot=bot,
            )
            create_view.group_name = "japan"
            create_view.update_embed()
            create_btn = next(
                c for c in create_view.children if isinstance(c, discord.ui.Button) and c.label == "Create"
            )
            inter_create_fail = FakeInteraction(user_id=100, channel=ch_pay)
            await create_btn.callback(inter_create_fail)
            assert inter_create_fail.response.deferred is True
            assert len(inter_create_fail.followup.messages) == 1
            assert inter_create_fail.followup.messages[0].get("ephemeral") is True
            assert "already exists" in (inter_create_fail.followup.messages[0]["content"] or "").lower()
            assert create_view._submitting is False
            assert create_view.created is False
            assert create_view.is_finished() is False

            # Change name to "kyoto" and retry
            create_view.group_name = "kyoto"
            create_view.update_embed()
            inter_create_retry = FakeInteraction(user_id=100, channel=ch_pay)
            await create_btn.callback(inter_create_retry)
            assert create_view.created is True
            assert create_view.is_finished() is True

            # 3. GroupEditView failure (remove non-zero member larry) -> followup error -> retry succeeds
            group = state.get_group_by_name("japan")
            assert group is not None
            edit_view = GroupEditView(100, group, state, runtime, firebase_mgr=repo, bot=bot)
            edit_view.selected_members = ["jaga"]  # tries to remove larry (-100.0)
            edit_btn = next(
                c for c in edit_view.children if isinstance(c, discord.ui.Button) and c.label == "Save"
            )
            inter_edit_fail = FakeInteraction(user_id=100, channel=ch_pay)
            await edit_btn.callback(inter_edit_fail)
            assert inter_edit_fail.response.deferred is True
            assert len(inter_edit_fail.followup.messages) == 1
            assert inter_edit_fail.followup.messages[0].get("ephemeral") is True
            assert "non-zero" in (inter_edit_fail.followup.messages[0]["content"] or "").lower()
            assert edit_view._submitting is False
            assert edit_view.saved is False
            assert edit_view.is_finished() is False

            # Restore larry and add tom, then retry
            edit_view.selected_members = ["jaga", "larry", "tom"]
            inter_edit_retry = FakeInteraction(user_id=100, channel=ch_pay)
            await edit_btn.callback(inter_edit_retry)
            assert edit_view.saved is True
            assert edit_view.is_finished() is True
            assert set(group.users) == {"jaga", "larry", "tom"}
        finally:
            runtime.stop_worker()

    asyncio.run(run())


def test_group_edit_view_save_blocked_after_caller_removed_and_cancel_blocked_while_submitting() -> None:
    async def run() -> None:
        repo, runtime = _make_seeded_runtime(
            groups={
                "g-japan": {
                    "name": "japan",
                    "isMain": False,
                    "baseCurrency": "JPY",
                    "paymentChannelId": None,
                    "logChannelId": None,
                    "balances": {"jaga": 0.0, "larry": 0.0},
                    "createdBy": "jaga",
                    "createdAt": TS,
                    "updatedAt": TS,
                }
            }
        )
        try:
            state = runtime.get_guild("1001")
            group = state.get_group_by_name("japan")
            assert group is not None
            ch_pay = FakeChannel(111)
            ch_log = FakeChannel(222)
            guild = FakeGuild(1001, channels={111: ch_pay, 222: ch_log})
            bot = FakeBot(channels={111: ch_pay, 222: ch_log})

            # 1. TOCTOU: jaga (user_id=100) opens GroupEditView, then is removed from group before clicking Save
            edit_view = GroupEditView(100, group, state, runtime, firebase_mgr=repo, bot=bot)
            edit_view.group_name = "hijacked"
            group.remove_members(["jaga"])

            edit_calls = 0
            orig_edit = runtime.edit_group

            def spy_edit(*args: Any, **kwargs: Any) -> Any:
                nonlocal edit_calls
                edit_calls += 1
                return orig_edit(*args, **kwargs)

            runtime.edit_group = spy_edit  # type: ignore[method-assign]
            save_btn = next(
                c for c in edit_view.children if isinstance(c, discord.ui.Button) and c.label == "Save"
            )
            inter = FakeInteraction(user_id=100, channel=ch_pay)
            await save_btn.callback(inter)

            assert edit_calls == 0
            assert group.name == "japan"
            assert edit_view.saved is False
            assert edit_view.is_finished() is True
            assert all(c.disabled for c in edit_view.children)
            assert len(inter.followup.messages) == 1
            assert inter.followup.messages[0].get("ephemeral") is True
            assert "no longer a member" in (inter.followup.messages[0]["content"] or "").lower()

            # 2. Cancel & select callbacks ignored while _submitting is True
            runtime.edit_group = orig_edit  # type: ignore[method-assign]
            group.add_members(["jaga"])

            setup_view = SetupView(100, runtime, repo, state, guild=guild)
            setup_view._submitting = True
            setup_cancel = next(
                c for c in setup_view.children if isinstance(c, discord.ui.Button) and c.label == "Cancel"
            )
            cancel_inter = FakeInteraction(user_id=100, channel=ch_pay)
            await setup_cancel.callback(cancel_inter)
            assert cancel_inter.response.deferred is True
            assert setup_view.cancelled is False
            assert setup_view.is_finished() is False

            edit_view2 = GroupEditView(100, group, state, runtime, firebase_mgr=repo, bot=bot)
            edit_view2._submitting = True
            grp_cancel = next(
                c for c in edit_view2.children if isinstance(c, discord.ui.Button) and c.label == "Cancel"
            )
            grp_cancel_inter = FakeInteraction(user_id=100, channel=ch_pay)
            await grp_cancel.callback(grp_cancel_inter)
            assert grp_cancel_inter.response.deferred is True
            assert edit_view2.cancelled is False
            assert edit_view2.is_finished() is False

            # 3. !group add with mix of existing & new members only lists newly added member in audit notice
            ch_log.sent.clear()
            ctx_add_mix = FakeContext("!group add japan jaga,tom", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_add_mix, runtime, repo)
            assert len(ch_log.sent) == 1
            assert "added member(s) tom " in ch_log.sent[-1]["content"]
            assert "jaga,tom" not in ch_log.sent[-1]["content"]

            # !group add with only already-existing members notes no new members added
            ctx_add_dup = FakeContext("!group add japan jaga,tom", guild=guild, channel=ch_pay, author_id=100)
            await handle_group_command(bot, ctx_add_dup, runtime, repo)
            assert "no new members added" in ch_log.sent[-1]["content"].lower()
        finally:
            runtime.stop_worker()

    asyncio.run(run())

