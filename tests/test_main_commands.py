import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import discord
import pytest

from payment.guild_runtime import GuildRuntimeManager

GUILD_A = 9001001
GUILD_B = 9002002
UNREGISTERED_GUILD = 9009999

MAIN_PAY_CH = 31001
MAIN_LOG_CH = 31002
JAPAN_PAY_CH = 31003
JAPAN_LOG_CH = 31004
OTHER_CH = 31099

ADMIN_ID = 700001
MEMBER_ID = 700002
OTHER_MEMBER_ID = 700003
OUTSIDER_ID = 700004
BOT_OWNER_TEST_ID = 799999


class InMemoryGuildRepo:
    def __init__(self, guilds: dict[str, dict] | None = None):
        self.guilds: dict[str, dict] = dict(guilds or {})
        self.guild_logs: list[dict] = []

    def load_guild(self, guild_id: str) -> dict | None:
        return self.guilds.get(str(guild_id))

    def save_guild_setup(
        self,
        guild_id,
        *,
        payment_channel_id,
        log_channel_id,
        base_currency,
        timestamp,
        initial_users=None,
        is_reconfigure=False,
    ):
        gid = str(guild_id)
        if not is_reconfigure or gid not in self.guilds:
            self.guilds[gid] = {
                "config": {"active": True, "setupComplete": True},
                "users": {
                    u: {"discordId": did} for u, did in (initial_users or {}).items()
                },
                "ledgers": {
                    "main": {
                        "name": "server",
                        "isMain": True,
                        "baseCurrency": base_currency,
                        "paymentChannelId": payment_channel_id,
                        "logChannelId": log_channel_id,
                        "balances": {u: 0.0 for u in (initial_users or {})},
                    }
                },
            }
        else:
            main = self.guilds[gid]["ledgers"]["main"]
            main["paymentChannelId"] = payment_channel_id
            main["logChannelId"] = log_channel_id
            main["baseCurrency"] = base_currency
            for u, did in (initial_users or {}).items():
                self.guilds[gid]["users"][u] = {"discordId": did}
                main["balances"][u] = 0.0

    def set_guild_active(self, guild_id, active, timestamp):
        self.guilds[str(guild_id)]["config"]["active"] = active

    def create_guild_user_batch(self, guild_id, username, discord_id, timestamp):
        g = self.guilds[str(guild_id)]
        g["users"][username] = {"discordId": discord_id}
        g["ledgers"]["main"]["balances"][username] = 0.0

    def delete_guild_user_batch(self, guild_id, username, group_ids, timestamp):
        g = self.guilds[str(guild_id)]
        g["users"].pop(username, None)
        g["ledgers"]["main"]["balances"].pop(username, None)
        for lid in group_ids:
            if lid in g["ledgers"]:
                g["ledgers"][lid]["balances"].pop(username, None)

    def update_guild_user_link(self, guild_id, username, discord_id, timestamp):
        self.guilds[str(guild_id)]["users"][username]["discordId"] = discord_id

    def create_guild_ledger(self, guild_id, ledger_id, data):
        self.guilds[str(guild_id)]["ledgers"][ledger_id] = dict(data)

    def update_guild_ledger(self, guild_id, ledger_id, updates, *, remove_members=()):
        ledger = self.guilds[str(guild_id)]["ledgers"][ledger_id]
        for k, v in updates.items():
            if k.startswith("balances."):
                ledger["balances"][k.split(".", 1)[1]] = v
            else:
                ledger[k] = v
        for m in remove_members:
            ledger["balances"].pop(m, None)

    def delete_guild_ledger(self, guild_id, ledger_id):
        self.guilds[str(guild_id)]["ledgers"].pop(ledger_id, None)

    def get_guild_ledger(self, guild_id, ledger_id):
        g = self.guilds.get(str(guild_id))
        if not g:
            return None
        return g["ledgers"].get(ledger_id)

    def update_ledger_balances(self, guild_id, ledger_id, balances, timestamp):
        g = self.guilds.get(str(guild_id))
        if g and ledger_id in g["ledgers"]:
            g["ledgers"][ledger_id]["balances"].update(balances)

    def write_guild_log(
        self,
        guild_id,
        log_type,
        channel,
        channel_id,
        entered_by,
        cmd,
        timestamp,
        *,
        ledger_id="main",
        ledger_name="server",
        **kwargs,
    ):
        entry = {
            "guild_id": str(guild_id),
            "type": log_type,
            "channel": channel,
            "channelId": channel_id,
            "enteredBy": entered_by,
            "command": cmd,
            "timestamp": timestamp,
            "ledgerId": ledger_id,
            "ledgerName": ledger_name,
            **kwargs,
        }
        self.guild_logs.append(entry)
        return f"log-{len(self.guild_logs)}"

    def get_guild_logs(self, guild_id, n, *, ledger_id="main", command_type="payment"):
        matching = [
            log
            for log in self.guild_logs
            if log["guild_id"] == str(guild_id)
            and log["ledgerId"] == ledger_id
            and (command_type is None or log["type"] == command_type)
        ]
        matching.sort(key=lambda item: item["timestamp"], reverse=True)
        return matching[:n]

    def write_bot_log(self):
        return None


class FakeSentMessage:
    def __init__(self, content=None, embed=None, view=None):
        self.content = content
        self.embed = embed
        self.view = view
        self.edits: list[dict] = []

    async def edit(self, content=None, *, embed=None, view=None):
        if content is not None:
            self.content = content
        if embed is not None:
            self.embed = embed
        if view is not None:
            self.view = view
        self.edits.append({"content": content, "embed": embed, "view": view})
        return self


class FakeTextChannel:
    def __init__(self, channel_id: int, name: str = "general"):
        self.id = channel_id
        self.name = name
        self.type = discord.ChannelType.text
        self.sent: list[dict] = []

    async def send(self, content=None, *, embed=None, view=None):
        msg = FakeSentMessage(content=content, embed=embed, view=view)
        self.sent.append({"content": content, "embed": embed, "view": view, "msg": msg})
        return msg


class FakeDMChannel:
    def __init__(self, channel_id: int = 88888):
        self.id = channel_id
        self.sent: list[dict] = []

    async def send(self, content=None, *, embed=None, view=None):
        msg = FakeSentMessage(content=content, embed=embed, view=view)
        self.sent.append({"content": content, "embed": embed, "view": view, "msg": msg})
        return msg


class FakeGuild:
    def __init__(self, guild_id: int, channels: dict[int, FakeTextChannel] | None = None):
        self.id = guild_id
        self._channels = dict(channels or {})

    def get_channel(self, channel_id: int):
        return self._channels.get(channel_id)


class FakeCommandContext:
    def __init__(
        self,
        *,
        content: str,
        guild: FakeGuild | None,
        channel,
        author_id: int = MEMBER_ID,
        author_name: str = "alice_dc",
        is_admin: bool = False,
        manage_guild: bool = False,
        command_name: str = "test",
    ):
        self.guild = guild
        self.channel = channel
        perms = SimpleNamespace(
            administrator=is_admin,
            manage_guild=manage_guild,
        )
        self.author = SimpleNamespace(
            id=author_id,
            name=author_name,
            guild_permissions=perms,
        )
        self.command = command_name
        self.message = SimpleNamespace(
            id=555666777,
            content=content,
            attachments=[],
            created_at=datetime(2026, 12, 27, 10, 0, 0, tzinfo=timezone.utc),
            reactions=[],
            delete=self._noop_async,
            add_reaction=self._add_reaction,
        )
        self.sent: list[dict] = []
        self.replies: list[dict] = []

    async def _noop_async(self, *args, **kwargs):
        return None

    async def _add_reaction(self, emoji):
        self.message.reactions.append(emoji)

    async def send(self, content=None, *, embed=None, view=None, delete_after=None):
        msg = FakeSentMessage(content=content, embed=embed, view=view)
        self.sent.append(
            {
                "content": content,
                "embed": embed,
                "view": view,
                "delete_after": delete_after,
                "msg": msg,
            }
        )
        return msg

    async def reply(self, content=None, *, embed=None, view=None):
        msg = FakeSentMessage(content=content, embed=embed, view=view)
        self.replies.append({"content": content, "embed": embed, "view": view, "msg": msg})
        return msg


def _make_seeded_repo() -> InMemoryGuildRepo:
    return InMemoryGuildRepo(
        {
            str(GUILD_A): {
                "config": {"active": True, "setupComplete": True},
                "users": {
                    "alice": {"discordId": str(MEMBER_ID)},
                    "bob": {"discordId": str(OTHER_MEMBER_ID)},
                    "charlie": {"discordId": None},
                },
                "ledgers": {
                    "main": {
                        "name": "server",
                        "isMain": True,
                        "baseCurrency": "HKD",
                        "paymentChannelId": MAIN_PAY_CH,
                        "logChannelId": MAIN_LOG_CH,
                        "balances": {"alice": 100.0, "bob": -100.0, "charlie": 0.0},
                    },
                    "grp-japan-id": {
                        "name": "japan",
                        "isMain": False,
                        "baseCurrency": "JPY",
                        "paymentChannelId": JAPAN_PAY_CH,
                        "logChannelId": JAPAN_LOG_CH,
                        "balances": {"alice": 500.0, "bob": -500.0},
                    },
                },
            },
            str(GUILD_B): {
                "config": {"active": True, "setupComplete": True},
                "users": {"dave": {"discordId": str(ADMIN_ID)}},
                "ledgers": {
                    "main": {
                        "name": "server",
                        "isMain": True,
                        "baseCurrency": "USD",
                        "paymentChannelId": 41001,
                        "logChannelId": 41002,
                        "balances": {"dave": 0.0},
                    }
                },
            },
        }
    )


@pytest.fixture
def bot_env():
    import main as main_mod
    from payment import payment_logic

    repo = _make_seeded_repo()
    manager = GuildRuntimeManager(repo)
    try:
        manager.start_worker()
        payment_logic.set_runtime_manager(manager)
        bot = main_mod.create_bot(manager, firebase_mgr=repo)

        main_pay_ch = FakeTextChannel(MAIN_PAY_CH, "payments")
        main_log_ch = FakeTextChannel(MAIN_LOG_CH, "payment-log")
        japan_pay_ch = FakeTextChannel(JAPAN_PAY_CH, "japan-trip")
        japan_log_ch = FakeTextChannel(JAPAN_LOG_CH, "japan-log")
        other_ch = FakeTextChannel(OTHER_CH, "general")
        channels = {
            MAIN_PAY_CH: main_pay_ch,
            MAIN_LOG_CH: main_log_ch,
            JAPAN_PAY_CH: japan_pay_ch,
            JAPAN_LOG_CH: japan_log_ch,
            OTHER_CH: other_ch,
        }
        guild_a = FakeGuild(GUILD_A, channels)
        guild_b = FakeGuild(GUILD_B, {41001: FakeTextChannel(41001, "b-pay")})
        unregistered = FakeGuild(
            UNREGISTERED_GUILD,
            {
                51001: FakeTextChannel(51001, "new-pay"),
                51002: FakeTextChannel(51002, "new-log"),
            },
        )

        bot.get_channel = lambda cid: channels.get(cid)

        yield SimpleNamespace(
            main=main_mod,
            bot=bot,
            repo=repo,
            manager=manager,
            guild_a=guild_a,
            guild_b=guild_b,
            unregistered=unregistered,
            channels=channels,
        )
    finally:
        manager.stop_worker(timeout=2.0)
        payment_logic.set_runtime_manager(None)


async def _invoke(bot, name: str, ctx: FakeCommandContext):
    cmd = bot.get_command(name)
    assert cmd is not None, f"Command !{name} is not registered"
    ctx.command = name
    await cmd.callback(ctx)


@pytest.mark.parametrize(
    "cmd_name,content",
    [
        ("pm", "!pm"),
        ("list", "!list"),
        ("history", "!history"),
        ("create", "!create alice"),
        ("delete", "!delete alice"),
        ("link", "!link alice 12345"),
        ("unlink", "!unlink alice"),
        ("users", "!users"),
        ("groups", "!groups"),
        ("group", "!group list"),
        ("switch", "!switch"),
    ],
)
def test_unregistered_guild_prompts_admin_to_run_setup(bot_env, cmd_name, content):
    ch = bot_env.unregistered.get_channel(51001)
    ctx = FakeCommandContext(
        content=content,
        guild=bot_env.unregistered,
        channel=ch,
        author_id=ADMIN_ID,
        is_admin=True,
    )
    asyncio.run(_invoke(bot_env.bot, cmd_name, ctx))
    assert len(ctx.sent) == 1
    assert "!setup" in (ctx.sent[0]["content"] or "")


@pytest.mark.parametrize(
    "cmd_name,content",
    [
        ("setup", "!setup"),
        ("switch", "!switch"),
        ("pm", "!pm"),
        ("list", "!list"),
        ("history", "!history"),
        ("create", "!create alice"),
        ("delete", "!delete alice"),
        ("link", "!link alice 12345"),
        ("unlink", "!unlink alice"),
        ("users", "!users"),
        ("groups", "!groups"),
        ("group", "!group list"),
    ],
)
def test_dm_rejects_server_commands(bot_env, cmd_name, content):
    dm = FakeDMChannel()
    ctx = FakeCommandContext(content=content, guild=None, channel=dm)
    asyncio.run(_invoke(bot_env.bot, cmd_name, ctx))
    assert len(ctx.sent) == 1
    assert ctx.sent[0]["content"] == "This command can only be used inside a Discord server."


def test_dm_allows_utility_commands(bot_env, monkeypatch):
    import main as main_mod

    enc_called = []
    dec_called = []

    async def fake_enc(ctx):
        enc_called.append(ctx)

    async def fake_dec(ctx):
        dec_called.append(ctx)

    monkeypatch.setattr(main_mod, "encrypt_command", fake_enc)
    monkeypatch.setattr(main_mod, "decrypt_command", fake_dec)

    async def run():
        dm = FakeDMChannel()
        info_ctx = FakeCommandContext(content="!info", guild=None, channel=dm)
        await _invoke(bot_env.bot, "info", info_ctx)
        assert len(info_ctx.sent) == 1
        assert isinstance(info_ctx.sent[0]["embed"], discord.Embed)

        cur_ctx = FakeCommandContext(content="!currencies", guild=None, channel=dm)
        await _invoke(bot_env.bot, "currencies", cur_ctx)
        assert "HKD" in (cur_ctx.sent[0]["content"] or "")

        enc_ctx = FakeCommandContext(content="!enc secret", guild=None, channel=dm)
        await _invoke(bot_env.bot, "encrypt", enc_ctx)
        assert len(enc_called) == 1

        dec_ctx = FakeCommandContext(content="!dec secret", guild=None, channel=dm)
        await _invoke(bot_env.bot, "decrypt", dec_ctx)
        assert len(dec_called) == 1

    asyncio.run(run())


def test_setup_and_switch_require_admin_or_bot_owner(bot_env, monkeypatch):
    import main as main_mod

    monkeypatch.setattr(main_mod, "BOT_OWNER_ID", BOT_OWNER_TEST_ID)

    async def run():
        # Regular member cannot run !setup on unregistered guild
        ch_new = bot_env.unregistered.get_channel(51001)
        reg_setup = FakeCommandContext(
            content="!setup <#51001> <#51002> -USD",
            guild=bot_env.unregistered,
            channel=ch_new,
            author_id=MEMBER_ID,
            is_admin=False,
            manage_guild=False,
        )
        await _invoke(bot_env.bot, "setup", reg_setup)
        assert "permission" in (reg_setup.sent[0]["content"] or "").lower()
        assert bot_env.manager.get_guild(UNREGISTERED_GUILD).setup_complete is False

        # Regular member cannot run !switch on registered guild
        reg_switch = FakeCommandContext(
            content="!switch",
            guild=bot_env.guild_a,
            channel=bot_env.channels[OTHER_CH],
            author_id=MEMBER_ID,
            is_admin=False,
            manage_guild=False,
        )
        await _invoke(bot_env.bot, "switch", reg_switch)
        assert "permission" in (reg_switch.sent[0]["content"] or "").lower()
        assert bot_env.manager.get_guild(GUILD_A).active is True

        # Admin (manage_guild) CAN run !setup shorthand
        admin_setup = FakeCommandContext(
            content="!setup <#51001> <#51002> -USD",
            guild=bot_env.unregistered,
            channel=ch_new,
            author_id=ADMIN_ID,
            manage_guild=True,
        )
        await _invoke(bot_env.bot, "setup", admin_setup)
        assert bot_env.manager.get_guild(UNREGISTERED_GUILD).setup_complete is True
        assert bot_env.manager.get_guild(UNREGISTERED_GUILD).main_ledger.base_currency == "USD"

        # BOT_OWNER_ID CAN run !switch even without guild_permissions
        owner_switch = FakeCommandContext(
            content="!switch",
            guild=bot_env.guild_a,
            channel=bot_env.channels[OTHER_CH],
            author_id=BOT_OWNER_TEST_ID,
            is_admin=False,
            manage_guild=False,
        )
        await _invoke(bot_env.bot, "switch", owner_switch)
        assert bot_env.manager.get_guild(GUILD_A).active is False
        # Guild B stays active (per-server isolation)
        assert bot_env.manager.get_guild(GUILD_B).active is True

        # Paused Guild A blocks !list
        paused_list = FakeCommandContext(
            content="!list",
            guild=bot_env.guild_a,
            channel=bot_env.channels[OTHER_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "list", paused_list)
        assert "paused" in (paused_list.sent[0]["content"] or "").lower() or "switch" in (paused_list.sent[0]["content"] or "").lower()

    asyncio.run(run())


def test_trusted_friends_user_management_in_main_payment_channel(bot_env):
    async def run():
        # Regular member outside main payment channel is rejected
        wrong_ch = FakeCommandContext(
            content="!create dave",
            guild=bot_env.guild_a,
            channel=bot_env.channels[OTHER_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "create", wrong_ch)
        assert f"<#{MAIN_PAY_CH}>" in (wrong_ch.sent[0]["content"] or "")
        assert "dave" not in bot_env.manager.get_guild(GUILD_A).users

        # Regular member in main payment channel can !create with @mention
        create_ctx = FakeCommandContext(
            content=f"!create dave <@{OUTSIDER_ID}>",
            guild=bot_env.guild_a,
            channel=bot_env.channels[MAIN_PAY_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "create", create_ctx)
        assert bot_env.manager.get_guild(GUILD_A).users["dave"] == str(OUTSIDER_ID)

        # Regular member can overwrite link on dave to a new Discord ID
        relink_ctx = FakeCommandContext(
            content="!link dave <@!700099>",
            guild=bot_env.guild_a,
            channel=bot_env.channels[MAIN_PAY_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "link", relink_ctx)
        assert bot_env.manager.get_guild(GUILD_A).users["dave"] == "700099"

        # 1:1 uniqueness still enforced when linking to alice's Discord ID
        dup_link_ctx = FakeCommandContext(
            content=f"!link dave <@{MEMBER_ID}>",
            guild=bot_env.guild_a,
            channel=bot_env.channels[MAIN_PAY_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "link", dup_link_ctx)
        assert "already linked" in (dup_link_ctx.sent[0]["msg"].content or "").lower()
        assert bot_env.manager.get_guild(GUILD_A).users["dave"] == "700099"

        # Regular member can !unlink dave
        unlink_ctx = FakeCommandContext(
            content="!unlink dave",
            guild=bot_env.guild_a,
            channel=bot_env.channels[MAIN_PAY_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "unlink", unlink_ctx)
        assert bot_env.manager.get_guild(GUILD_A).users["dave"] is None

        # Regular member can !delete dave (balance is 0.0)
        del_ctx = FakeCommandContext(
            content="!delete dave",
            guild=bot_env.guild_a,
            channel=bot_env.channels[MAIN_PAY_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "delete", del_ctx)
        assert "dave" not in bot_env.manager.get_guild(GUILD_A).users

        # !users lists sorted remaining users with link status
        users_ctx = FakeCommandContext(
            content="!users",
            guild=bot_env.guild_a,
            channel=bot_env.channels[OTHER_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "users", users_ctx)
        users_text = users_ctx.sent[0]["content"] or ""
        assert "alice" in users_text and f"<@{MEMBER_ID}>" in users_text
        assert "charlie" in users_text and "unlinked" in users_text.lower()

    asyncio.run(run())


def test_list_and_history_group_logging_and_auto_default_footer(bot_env):
    """Review Focus #2: group-scoped !list and !history log once under group ledgerId, never under main."""
    # Seed a payment log inside japan so !history -g japan returns it with JPY currency
    bot_env.repo.write_guild_log(
        GUILD_A,
        "payment",
        "payment",
        JAPAN_PAY_CH,
        "alice_dc",
        "!pm -g japan bob owe alice 500 ramen",
        datetime(2026, 12, 27, 9, 0, 0, tzinfo=timezone.utc),
        ledger_id="grp-japan-id",
        ledger_name="japan",
        payers="bob",
        operation="owe",
        payees="alice",
        amount=500.0,
        currency="JPY",
        reason=" (ramen)",
        cancelled=False,
    )

    async def run():
        before_count = len(bot_env.repo.guild_logs)

        # 1. Explicit !list -g japan
        list_ctx = FakeCommandContext(
            content="!list -g japan",
            guild=bot_env.guild_a,
            channel=bot_env.channels[OTHER_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "list", list_ctx)
        list_text = list_ctx.sent[0]["content"] or ""
        assert "Group: japan (JPY)" in list_text
        assert "500.0" in list_text

        new_logs = bot_env.repo.guild_logs[before_count:]
        assert len(new_logs) == 1
        assert new_logs[0]["ledgerId"] == "grp-japan-id"
        assert new_logs[0]["ledgerName"] == "japan"
        assert new_logs[0]["type"] == "read"
        assert [l for l in new_logs if l["ledgerId"] == "main"] == []

        # 2. Explicit !history -g japan
        before_hist = len(bot_env.repo.guild_logs)
        hist_ctx = FakeCommandContext(
            content="!history -g japan",
            guild=bot_env.guild_a,
            channel=bot_env.channels[OTHER_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "history", hist_ctx)
        hist_text = hist_ctx.sent[0]["msg"].content or ""
        assert "History — Group: japan" in hist_text
        assert "bob owe alice $500.0" in hist_text
        assert "JPY" in hist_text

        hist_new_logs = bot_env.repo.guild_logs[before_hist:]
        assert len(hist_new_logs) == 1
        assert hist_new_logs[0]["ledgerId"] == "grp-japan-id"
        assert hist_new_logs[0]["type"] == "read"
        assert [l for l in hist_new_logs if l["ledgerId"] == "main"] == []

        # 3. Auto-default !list in uniquely linked japan channel appends footer & logs under japan
        before_auto = len(bot_env.repo.guild_logs)
        auto_list_ctx = FakeCommandContext(
            content="!list",
            guild=bot_env.guild_a,
            channel=bot_env.channels[JAPAN_PAY_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "list", auto_list_ctx)
        auto_text = auto_list_ctx.sent[0]["content"] or ""
        assert "-# Showing group 'japan' (linked here)" in auto_text

        auto_logs = bot_env.repo.guild_logs[before_auto:]
        assert len(auto_logs) == 1
        assert auto_logs[0]["ledgerId"] == "grp-japan-id"
        assert [l for l in auto_logs if l["ledgerId"] == "main"] == []

    asyncio.run(run())


def test_info_sends_embed_under_4096_chars(bot_env):
    ctx = FakeCommandContext(
        content="!info",
        guild=bot_env.guild_a,
        channel=bot_env.channels[OTHER_CH],
        author_id=MEMBER_ID,
    )
    asyncio.run(_invoke(bot_env.bot, "info", ctx))
    assert len(ctx.sent) == 1
    embed = ctx.sent[0]["embed"]
    assert isinstance(embed, discord.Embed)
    assert embed.description is not None
    assert 0 < len(embed.description) <= 4096
    for heading in ("General", "Setup & Users", "Groups", "Payment", "Utilities"):
        assert heading in embed.description


def test_notify_error_falls_back_to_application_info_and_survives_dm_failure(
    bot_env, monkeypatch
):
    import main as main_mod

    monkeypatch.setattr(main_mod, "BOT_OWNER_ID", None)

    app_info_calls = 0
    dm_attempts: list[str] = []

    class FailingDMUser:
        async def send(self, content):
            dm_attempts.append(content)
            raise RuntimeError("Cannot send messages to this user")

    async def fake_application_info():
        nonlocal app_info_calls
        app_info_calls += 1
        return SimpleNamespace(owner=SimpleNamespace(id=888777666))

    async def fake_fetch_user(uid):
        assert uid == 888777666
        return FailingDMUser()

    bot_env.bot.application_info = fake_application_info
    bot_env.bot.fetch_user = fake_fetch_user

    ctx = FakeCommandContext(
        content="!list",
        guild=bot_env.guild_a,
        channel=bot_env.channels[OTHER_CH],
        author_id=MEMBER_ID,
        command_name="list",
    )

    async def run():
        await bot_env.bot.notify_error(ctx, ValueError("boom"))
        # Calling again should use cached owner id rather than re-fetching application_info
        await bot_env.bot.notify_error(ctx, ValueError("boom2"))

    asyncio.run(run())

    assert app_info_calls == 1
    assert len(dm_attempts) == 2
    assert len(ctx.sent) == 2
    assert "<@888777666>" in (ctx.sent[0]["content"] or "")


def test_group_commands_do_not_double_log_under_main(bot_env):
    """Review Focus #2: !group info japan logs once under japan ledgerId, zero times under main."""

    async def run():
        before = len(bot_env.repo.guild_logs)
        ctx = FakeCommandContext(
            content="!group info japan",
            guild=bot_env.guild_a,
            channel=bot_env.channels[OTHER_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "group", ctx)
        assert "Group Info: japan (JPY)" in (ctx.sent[0]["content"] or "")
        new_logs = bot_env.repo.guild_logs[before:]
        assert len(new_logs) == 1
        assert new_logs[0]["ledgerId"] == "grp-japan-id"
        assert [l for l in new_logs if l["ledgerId"] == "main"] == []

        # !groups logs once under main (not twice)
        before_groups = len(bot_env.repo.guild_logs)
        gctx = FakeCommandContext(
            content="!groups",
            guild=bot_env.guild_a,
            channel=bot_env.channels[OTHER_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "groups", gctx)
        assert "japan" in (gctx.sent[0]["content"] or "")
        groups_logs = bot_env.repo.guild_logs[before_groups:]
        assert len(groups_logs) == 1
        assert groups_logs[0]["ledgerId"] == "main"

    asyncio.run(run())


def test_pm_channel_gating_allows_main_and_group_channels_only(bot_env, monkeypatch):
    import main as main_mod

    pm_calls: list[int] = []

    async def fake_payment_system(bot, ctx, runtime_manager=None):
        pm_calls.append(ctx.channel.id)

    monkeypatch.setattr(main_mod, "payment_system", fake_payment_system)

    async def run():
        # Unrelated channel rejected with hint pointing to main payment channel
        bad_ctx = FakeCommandContext(
            content="!pm",
            guild=bot_env.guild_a,
            channel=bot_env.channels[OTHER_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "pm", bad_ctx)
        assert pm_calls == []
        assert f"<#{MAIN_PAY_CH}>" in (bad_ctx.sent[0]["content"] or "")

        # Main payment channel allowed
        main_ctx = FakeCommandContext(
            content="!pm",
            guild=bot_env.guild_a,
            channel=bot_env.channels[MAIN_PAY_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "pm", main_ctx)

        # Group-linked payment channel allowed
        grp_ctx = FakeCommandContext(
            content="!pm",
            guild=bot_env.guild_a,
            channel=bot_env.channels[JAPAN_PAY_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "pm", grp_ctx)

        assert pm_calls == [MAIN_PAY_CH, JAPAN_PAY_CH]

    asyncio.run(run())


def test_status_reports_dm_unregistered_active_and_stopped(bot_env):
    async def run():
        # DM
        dm_ctx = FakeCommandContext(content="!status", guild=None, channel=FakeDMChannel())
        await _invoke(bot_env.bot, "status", dm_ctx)
        assert "online" in (dm_ctx.sent[0]["content"] or "").lower()

        # Unregistered guild
        unreg_ctx = FakeCommandContext(
            content="!status",
            guild=bot_env.unregistered,
            channel=bot_env.unregistered.get_channel(51001),
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "status", unreg_ctx)
        assert "!setup" in (unreg_ctx.sent[0]["content"] or "")

        # Active guild
        act_ctx = FakeCommandContext(
            content="!status",
            guild=bot_env.guild_a,
            channel=bot_env.channels[OTHER_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "status", act_ctx)
        act_text = act_ctx.sent[0]["content"] or ""
        assert "active" in act_text.lower()
        assert f"<#{MAIN_PAY_CH}>" in act_text
        assert "HKD" in act_text

        # Stopped guild
        bot_env.manager.toggle_active(GUILD_A, datetime(2026, 12, 27, 10, 0, tzinfo=timezone.utc))
        stop_ctx = FakeCommandContext(
            content="!status",
            guild=bot_env.guild_a,
            channel=bot_env.channels[OTHER_CH],
            author_id=MEMBER_ID,
        )
        await _invoke(bot_env.bot, "status", stop_ctx)
        assert "stopped" in (stop_ctx.sent[0]["content"] or "").lower()

    asyncio.run(run())
