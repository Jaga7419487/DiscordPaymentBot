from __future__ import annotations

import threading
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from constants import SUPPORTED_CURRENCY, TIMEZONE, UNIFIED_CURRENCY
from payment.ledger import PaymentLedger
from payment.sync_worker import SyncWorker
from utils import is_valid_group_name, is_valid_identifier

_UNSET = object()

_FLUSH_TIMEOUT_SECONDS = 10.0
_FLUSH_TIMEOUT_MSG = "Timed out flushing pending balance writes; please try again."
_NOT_SET_UP_MSG = (
    "This server is not set up yet. A server admin (Manage Server or Administrator) "
    "should run !setup first."
)


@dataclass
class LedgerScope:
    """Lightweight runtime bundle passed to PaymentPipeline for a single target ledger."""

    guild_id: str
    ledger: PaymentLedger
    log_channel_id: int
    user_discord_map: dict[str, str | None]
    main_payment_channel_id: int
    group_payment_channel_ids: tuple[int, ...]


@dataclass
class GuildState:
    """In-memory runtime snapshot for a single Discord server."""

    guild_id: str
    active: bool = False
    setup_complete: bool = False
    users: dict[str, str | None] = field(default_factory=dict)
    main_ledger: PaymentLedger | None = None
    groups: dict[str, PaymentLedger] = field(default_factory=dict)

    def get_username_by_discord_id(self, discord_id: int | str | None) -> str | None:
        """Return the bot username linked to ``discord_id``, or ``None`` if unlinked."""
        if discord_id is None:
            return None
        target = str(discord_id)
        for username, uid in self.users.items():
            if uid is not None and str(uid) == target:
                return username
        return None

    def get_ledger(self, ledger_id: str) -> PaymentLedger | None:
        """Return the main ledger or custom group ledger by ``ledger_id``."""
        if ledger_id == "main":
            return self.main_ledger
        return self.groups.get(ledger_id)

    def get_group_by_name(self, name: str) -> PaymentLedger | None:
        """Look up a custom group by case-insensitive lowercase name."""
        if not isinstance(name, str):
            return None
        target = name.strip().lower()
        for group in self.groups.values():
            if group.name.lower() == target:
                return group
        return None

    def get_user_groups(self, username: str) -> list[PaymentLedger]:
        """Return all custom groups containing ``username``, sorted alphabetically by name."""
        return sorted(
            (group for group in self.groups.values() if group.has_member(username)),
            key=lambda g: g.name,
        )

    def get_allowed_payment_channels(self) -> set[int]:
        """Return the union of main and custom-group payment channel IDs."""
        channels: set[int] = set()
        if (
            self.main_ledger is not None
            and self.main_ledger.payment_channel_id is not None
        ):
            channels.add(self.main_ledger.payment_channel_id)
        for group in self.groups.values():
            if group.payment_channel_id is not None:
                channels.add(group.payment_channel_id)
        return channels

    def get_log_channel_id(self, ledger_id: str) -> int | None:
        """Return ``group.log_channel_id`` if set for a non-main ledger, else ``main.log_channel_id``."""
        if ledger_id != "main":
            group = self.groups.get(ledger_id)
            if group is not None and group.log_channel_id is not None:
                return group.log_channel_id
        if self.main_ledger is not None:
            return self.main_ledger.log_channel_id
        return None

    def make_scope(self, ledger_id: str) -> LedgerScope | None:
        """Construct a ``LedgerScope`` for ``ledger_id``, or ``None`` if unavailable."""
        ledger = self.get_ledger(ledger_id)
        if ledger is None or self.main_ledger is None:
            return None
        main_payment_ch = self.main_ledger.payment_channel_id
        if main_payment_ch is None:
            return None
        log_ch = self.get_log_channel_id(ledger_id)
        if log_ch is None:
            log_ch = main_payment_ch
        group_pay_chs = tuple(
            dict.fromkeys(
                g.payment_channel_id
                for g in self.groups.values()
                if g.payment_channel_id is not None
            )
        )
        return LedgerScope(
            guild_id=self.guild_id,
            ledger=ledger,
            log_channel_id=log_ch,
            user_discord_map=dict(self.users),
            main_payment_channel_id=main_payment_ch,
            group_payment_channel_ids=group_pay_chs,
        )

    def resolve_target_ledger(
        self,
        channel_id: int,
        author_discord_id: int | str | None,
        *,
        explicit_target: str | None = None,
    ) -> tuple[PaymentLedger | None, str | None, bool]:
        """Resolve the target ledger per Spec §7.4.

        Returns ``(ledger, error, auto_selected)``.
        """
        if not self.setup_complete or self.main_ledger is None:
            return None, _NOT_SET_UP_MSG, False

        if explicit_target is not None:
            target = explicit_target.strip().lower()
            if not target:
                return (
                    None,
                    "Please specify a group name after -g (e.g. -g japan or -g server).",
                    False,
                )
            if target in ("server", "main"):
                return self.main_ledger, None, False

            username = self.get_username_by_discord_id(author_discord_id)
            if username is None:
                channel_hint = (
                    f"<#{self.main_ledger.payment_channel_id}>"
                    if self.main_ledger.payment_channel_id is not None
                    else "the main payment channel"
                )
                return (
                    None,
                    f"Your Discord account is not linked to a bot user yet. "
                    f"Ask or run !link <name> @yourself in {channel_hint}.",
                    False,
                )

            group = self.get_group_by_name(target)
            if group is None:
                return None, f"Group '{target}' not found.", False

            if not group.has_member(username):
                return None, f"You are not a member of group '{group.name}'.", False

            return group, None, False

        # Implicit resolution: uniquely linked group channel (excluding main payment channel)
        if channel_id != self.main_ledger.payment_channel_id:
            linked_groups = [
                g for g in self.groups.values() if g.payment_channel_id == channel_id
            ]
            if len(linked_groups) == 1:
                candidate = linked_groups[0]
                username = self.get_username_by_discord_id(author_discord_id)
                if username is not None and candidate.has_member(username):
                    return candidate, None, True

        return self.main_ledger, None, False

    def build_scopes_for_discord_user(
        self, discord_id: int | str | None
    ) -> list[dict[str, Any]]:
        """Build serialized receipt/UI scopes ``[main_scope, *caller_groups_sorted]``."""
        if self.main_ledger is None:
            return []

        mapped_name = self.get_username_by_discord_id(discord_id)
        main_users = list(self.main_ledger.users)
        scopes: list[dict[str, Any]] = [
            {
                "ledgerId": "main",
                "name": self.main_ledger.name,
                "isMain": True,
                "baseCurrency": self.main_ledger.base_currency,
                "users": main_users,
                "defaultPayer": mapped_name if mapped_name in main_users else None,
            }
        ]

        if mapped_name is not None:
            for group in self.get_user_groups(mapped_name):
                group_users = list(group.users)
                scopes.append(
                    {
                        "ledgerId": group.ledger_id,
                        "name": group.name,
                        "isMain": False,
                        "baseCurrency": group.base_currency,
                        "users": group_users,
                        "defaultPayer": (
                            mapped_name if mapped_name in group_users else None
                        ),
                    }
                )

        return scopes


class GuildRuntimeManager:
    """Lazy, thread-safe per-guild state cache, SyncWorker owner, and CRUD coordinator."""

    def __init__(
        self,
        firebase_mgr: Any = None,
        *,
        sync_worker: SyncWorker | None = None,
    ) -> None:
        self._firebase_mgr = firebase_mgr
        self._lock = threading.RLock()
        self._guilds: dict[str, GuildState] = {}
        self.sync_worker: SyncWorker = (
            sync_worker
            if sync_worker is not None
            else SyncWorker(
                repo=firebase_mgr,
                repo_getter=self._get_repo if firebase_mgr is None else None,
            )
        )

    def _get_repo(self) -> Any:
        if self._firebase_mgr is not None:
            return self._firebase_mgr
        from firebase_manager import get_firebase_manager

        return get_firebase_manager()

    @property
    def repo(self) -> Any:
        """Return the backing Firestore repository, resolving lazily if needed."""
        return self._get_repo()

    def start_worker(self) -> None:
        """Start the single shared SyncWorker thread (idempotent)."""
        self.sync_worker.start()

    def stop_worker(self, timeout: float | None = None) -> None:
        """Drain and stop the single shared SyncWorker thread (idempotent)."""
        self.sync_worker.stop(timeout=timeout)

    def _build_ledger(
        self,
        guild_id: str,
        ledger_id: str,
        data: Mapping[str, Any],
    ) -> PaymentLedger:
        is_main = bool(data.get("isMain", ledger_id == "main"))
        name = str(data.get("name") or ("server" if is_main else ledger_id))
        base_currency = str(data.get("baseCurrency") or UNIFIED_CURRENCY).upper()
        pay_ch = data.get("paymentChannelId")
        log_ch = data.get("logChannelId")
        balances = data.get("balances") or {}
        return PaymentLedger(
            repo=self._firebase_mgr,
            initial_records=balances,
            guild_id=guild_id,
            ledger_id=ledger_id,
            name=name,
            is_main=is_main,
            base_currency=base_currency,
            payment_channel_id=int(pay_ch) if pay_ch is not None else None,
            log_channel_id=int(log_ch) if log_ch is not None else None,
            sync_worker=self.sync_worker,
        )

    def get_guild(self, guild_id: int | str) -> GuildState:
        """Return cached ``GuildState`` for ``guild_id``, loading lazily from Firestore."""
        gid = str(guild_id)
        with self._lock:
            cached = self._guilds.get(gid)
            if cached is not None:
                return cached

            raw = self._get_repo().load_guild(gid)
            if raw is None:
                state = GuildState(guild_id=gid, active=False, setup_complete=False)
            else:
                config = raw.get("config") or {}
                raw_users = raw.get("users") or {}
                raw_ledgers = raw.get("ledgers") or {}

                users: dict[str, str | None] = {}
                for uname, udata in raw_users.items():
                    did = (
                        udata.get("discordId") if isinstance(udata, Mapping) else None
                    )
                    users[uname] = str(did) if did is not None else None

                main_ledger: PaymentLedger | None = None
                groups: dict[str, PaymentLedger] = {}
                for lid, ldata in raw_ledgers.items():
                    if not isinstance(ldata, Mapping):
                        continue
                    ledger = self._build_ledger(gid, lid, ldata)
                    if lid == "main" or ledger.is_main:
                        main_ledger = ledger
                    else:
                        groups[lid] = ledger

                setup_complete = (
                    bool(config.get("setupComplete", False))
                    and main_ledger is not None
                )
                active = bool(config.get("active", False))
                state = GuildState(
                    guild_id=gid,
                    active=active,
                    setup_complete=setup_complete,
                    users=users,
                    main_ledger=main_ledger,
                    groups=groups,
                )

            self._guilds[gid] = state
            return state

    def invalidate_guild(self, guild_id: int | str) -> None:
        """Evict ``guild_id`` from the in-memory cache so the next lookup reloads from Firestore."""
        gid = str(guild_id)
        with self._lock:
            self._guilds.pop(gid, None)

    def save_setup(
        self,
        guild_id: int | str,
        *,
        payment_channel_id: int,
        log_channel_id: int | None,
        base_currency: str,
        timestamp: datetime,
        initial_users: Mapping[str, str | None] | None = None,
    ) -> tuple[bool, str, GuildState]:
        """Persist first-time server setup or reconfigure an existing server."""
        gid = str(guild_id)
        with self._lock:
            state = self.get_guild(gid)
            currency = (base_currency or UNIFIED_CURRENCY).strip().upper()
            if currency not in SUPPORTED_CURRENCY:
                return False, f"Unsupported currency '{currency}'.", state

            resolved_pay_ch = int(payment_channel_id)
            resolved_log_ch = (
                resolved_pay_ch if log_channel_id is None else int(log_channel_id)
            )
            is_reconfigure = state.setup_complete and state.main_ledger is not None

            currency_changed = (
                is_reconfigure
                and state.main_ledger is not None
                and currency != state.main_ledger.base_currency
            )
            if currency_changed:
                assert state.main_ledger is not None
                if not state.main_ledger.all_balances_zero():
                    return (
                        False,
                        f"Cannot change base currency from {state.main_ledger.base_currency} "
                        f"to {currency} while any server balance is non-zero.",
                        state,
                    )

            existing_discord_ids = {
                str(uid) for uid in state.users.values() if uid is not None
            }
            new_users: dict[str, str | None] = {}
            for raw_name, raw_did in (initial_users or {}).items():
                uname = (raw_name or "").strip().lower()
                if not is_valid_identifier(uname):
                    return (
                        False,
                        f"Invalid username '{raw_name}'. Use 1-32 lowercase letters, numbers, '_' or '-'.",
                        state,
                    )
                if uname in state.users or uname in new_users:
                    # Preserve existing user and balance on reconfigure / skip duplicate input
                    continue
                did = str(raw_did).strip() if raw_did is not None else None
                if did == "":
                    did = None
                if did is not None and did in existing_discord_ids:
                    return (
                        False,
                        f"Discord user <@{did}> is already linked to another bot user.",
                        state,
                    )
                new_users[uname] = did
                if did is not None:
                    existing_discord_ids.add(did)

            if currency_changed:
                assert state.main_ledger is not None
                if not self.sync_worker.flush(timeout=_FLUSH_TIMEOUT_SECONDS):
                    return False, _FLUSH_TIMEOUT_MSG, state
                if not state.main_ledger.all_balances_zero():
                    return (
                        False,
                        f"Cannot change base currency from {state.main_ledger.base_currency} "
                        f"to {currency} while any server balance is non-zero.",
                        state,
                    )

            self._get_repo().save_guild_setup(
                gid,
                payment_channel_id=resolved_pay_ch,
                log_channel_id=resolved_log_ch,
                base_currency=currency,
                timestamp=timestamp,
                initial_users=new_users or None,
                is_reconfigure=is_reconfigure,
            )

            if is_reconfigure:
                assert state.main_ledger is not None
                state.setup_complete = True
                state.main_ledger.payment_channel_id = resolved_pay_ch
                state.main_ledger.log_channel_id = resolved_log_ch
                state.main_ledger.base_currency = currency
                if new_users:
                    for uname, did in new_users.items():
                        state.users[uname] = did
                    state.main_ledger.add_members(list(new_users.keys()))
                return (
                    True,
                    f"Server settings updated! Payment: <#{resolved_pay_ch}>, "
                    f"Log: <#{resolved_log_ch}>, Currency: {currency}.",
                    state,
                )

            state.setup_complete = True
            state.active = True
            state.users = dict(new_users)
            state.main_ledger = PaymentLedger(
                repo=self._firebase_mgr,
                initial_records={u: 0.0 for u in new_users},
                guild_id=gid,
                ledger_id="main",
                name="server",
                is_main=True,
                base_currency=currency,
                payment_channel_id=resolved_pay_ch,
                log_channel_id=resolved_log_ch,
                sync_worker=self.sync_worker,
            )
            return (
                True,
                f"Server setup complete! Payment: <#{resolved_pay_ch}>, "
                f"Log: <#{resolved_log_ch}>, Currency: {currency}.",
                state,
            )

    def toggle_active(self, guild_id: int | str, timestamp: datetime) -> bool:
        """Toggle a guild's active/paused state in Firestore and memory."""
        gid = str(guild_id)
        with self._lock:
            state = self.get_guild(gid)
            new_active = not state.active
            self._get_repo().set_guild_active(gid, new_active, timestamp)
            state.active = new_active
            return new_active

    def create_user(
        self,
        guild_id: int | str,
        name: str,
        discord_id: str | None,
        timestamp: datetime,
    ) -> tuple[bool, str]:
        """Validate, flush pending balance writes, and create a new guild bot user."""
        gid = str(guild_id)
        with self._lock:
            state = self.get_guild(gid)
            if not state.setup_complete or state.main_ledger is None:
                return False, _NOT_SET_UP_MSG

            uname = (name or "").strip().lower()
            if not is_valid_identifier(uname):
                return (
                    False,
                    f"Invalid username '{name}'. Use 1-32 lowercase letters, numbers, '_' or '-'.",
                )
            if uname in state.users:
                return False, f"User '{uname}' already exists."

            did = str(discord_id).strip() if discord_id is not None else None
            if did == "":
                did = None
            if did is not None:
                existing = state.get_username_by_discord_id(did)
                if existing is not None:
                    return (
                        False,
                        f"Discord user <@{did}> is already linked to '{existing}'.",
                    )

            if not self.sync_worker.flush(timeout=_FLUSH_TIMEOUT_SECONDS):
                return False, _FLUSH_TIMEOUT_MSG

            self._get_repo().create_guild_user_batch(gid, uname, did, timestamp)
            state.users[uname] = did
            state.main_ledger.add_members([uname])
            suffix = f" linked to <@{did}>." if did is not None else "."
            return True, f"Created user '{uname}'{suffix}"

    def link_user(
        self,
        guild_id: int | str,
        name: str,
        discord_id: str,
        timestamp: datetime,
    ) -> tuple[bool, str]:
        """Link (or re-link) a guild bot user to a Discord ID, enforcing 1:1 uniqueness."""
        gid = str(guild_id)
        with self._lock:
            state = self.get_guild(gid)
            if not state.setup_complete or state.main_ledger is None:
                return False, _NOT_SET_UP_MSG

            uname = (name or "").strip().lower()
            if uname not in state.users:
                return False, f"User '{uname}' does not exist."

            did = str(discord_id).strip() if discord_id is not None else ""
            if not did:
                return False, "Discord ID is required to link a user."
            existing = state.get_username_by_discord_id(did)
            if existing is not None and existing != uname:
                return (
                    False,
                    f"Discord user <@{did}> is already linked to '{existing}'.",
                )

            self._get_repo().update_guild_user_link(gid, uname, did, timestamp)
            state.users[uname] = did
            return True, f"Linked '{uname}' to <@{did}>."

    def unlink_user(
        self,
        guild_id: int | str,
        name: str,
        timestamp: datetime,
    ) -> tuple[bool, str]:
        """Unlink a Discord account from a guild bot user while preserving balances."""
        gid = str(guild_id)
        with self._lock:
            state = self.get_guild(gid)
            if not state.setup_complete or state.main_ledger is None:
                return False, _NOT_SET_UP_MSG

            uname = (name or "").strip().lower()
            if uname not in state.users:
                return False, f"User '{uname}' does not exist."

            self._get_repo().update_guild_user_link(gid, uname, None, timestamp)
            state.users[uname] = None
            return True, f"Unlinked Discord account from '{uname}'."

    def delete_user(
        self,
        guild_id: int | str,
        name: str,
        timestamp: datetime,
    ) -> tuple[bool, str]:
        """Delete a guild user if all balances are strictly 0.0 and not sole group member."""
        gid = str(guild_id)
        with self._lock:
            state = self.get_guild(gid)
            if not state.setup_complete or state.main_ledger is None:
                return False, _NOT_SET_UP_MSG

            uname = (name or "").strip().lower()
            if uname not in state.users:
                return False, f"User '{uname}' does not exist."

            def _check_zero_and_sole() -> tuple[str | None, list[PaymentLedger]]:
                assert state.main_ledger is not None
                if (
                    state.main_ledger.has_member(uname)
                    and state.main_ledger.member_balance(uname) != 0.0
                ):
                    bal = state.main_ledger.member_balance(uname)
                    return (
                        f"Cannot delete '{uname}': non-zero balance ({bal} {state.main_ledger.base_currency}) "
                        "in server ledger.",
                        [],
                    )
                groups_for_user = state.get_user_groups(uname)
                for group in groups_for_user:
                    if group.member_balance(uname) != 0.0:
                        bal = group.member_balance(uname)
                        return (
                            f"Cannot delete '{uname}': non-zero balance ({bal} {group.base_currency}) "
                            f"in group '{group.name}'.",
                            [],
                        )
                    if len(group.users) <= 1:
                        return (
                            f"Cannot delete '{uname}': sole remaining member of group '{group.name}'. "
                            f"Run `!group delete {group.name}` first.",
                            [],
                        )
                return None, groups_for_user

            guard_err, user_groups = _check_zero_and_sole()
            if guard_err is not None:
                return False, guard_err

            if not self.sync_worker.flush(timeout=_FLUSH_TIMEOUT_SECONDS):
                return False, _FLUSH_TIMEOUT_MSG

            guard_err, user_groups = _check_zero_and_sole()
            if guard_err is not None:
                return False, guard_err

            group_ids = [group.ledger_id for group in user_groups]
            self._get_repo().delete_guild_user_batch(gid, uname, group_ids, timestamp)

            del state.users[uname]
            state.main_ledger.remove_members([uname])
            for group in user_groups:
                group.remove_members([uname])
            return True, f"Deleted user '{uname}'."

    def create_group(
        self,
        guild_id: int | str,
        *,
        creator_username: str,
        name: str,
        members: Sequence[str],
        base_currency: str | None = None,
        payment_channel_id: int | None = None,
        log_channel_id: int | None = None,
        timestamp: datetime,
    ) -> tuple[bool, str, PaymentLedger | None]:
        """Create a new custom group ledger with a UUID4 ``ledger_id``."""
        gid = str(guild_id)
        with self._lock:
            state = self.get_guild(gid)
            if not state.setup_complete or state.main_ledger is None:
                return False, _NOT_SET_UP_MSG, None

            creator = (creator_username or "").strip().lower()
            if creator not in state.users:
                return (
                    False,
                    f"Creator '{creator_username}' is not a registered user in this server.",
                    None,
                )

            group_name = (name or "").strip().lower()
            if not is_valid_group_name(group_name):
                return (
                    False,
                    f"Invalid or reserved group name '{name}'. Use 1-32 lowercase letters, "
                    "numbers, '_' or '-' (cannot be a reserved name).",
                    None,
                )
            if state.get_group_by_name(group_name) is not None:
                return False, f"Group '{group_name}' already exists.", None

            currency = (
                base_currency.strip().upper()
                if base_currency and base_currency.strip()
                else state.main_ledger.base_currency
            )
            if currency not in SUPPORTED_CURRENCY:
                return False, f"Unsupported currency '{currency}'.", None

            normalized = [
                m.strip().lower() for m in members if isinstance(m, str) and m.strip()
            ]
            unknown = list(dict.fromkeys(m for m in normalized if m not in state.users))
            if unknown:
                return False, f"Unknown server user(s): {', '.join(unknown)}.", None

            member_list = list(dict.fromkeys([*normalized, creator]))
            group_id = str(uuid.uuid4())
            ts = timestamp.astimezone(TIMEZONE)
            balances = {member: 0.0 for member in member_list}
            pay_ch = int(payment_channel_id) if payment_channel_id is not None else None
            log_ch = int(log_channel_id) if log_channel_id is not None else None

            doc_data: dict[str, Any] = {
                "name": group_name,
                "isMain": False,
                "baseCurrency": currency,
                "paymentChannelId": pay_ch,
                "logChannelId": log_ch,
                "balances": balances,
                "createdBy": creator,
                "createdAt": ts,
                "updatedAt": ts,
            }
            self._get_repo().create_guild_ledger(gid, group_id, doc_data)

            ledger = PaymentLedger(
                repo=self._firebase_mgr,
                initial_records=balances,
                guild_id=gid,
                ledger_id=group_id,
                name=group_name,
                is_main=False,
                base_currency=currency,
                payment_channel_id=pay_ch,
                log_channel_id=log_ch,
                sync_worker=self.sync_worker,
            )
            state.groups[group_id] = ledger
            return (
                True,
                f"Created group '{group_name}' ({currency}) with {len(member_list)} member(s).",
                ledger,
            )

    def edit_group(
        self,
        guild_id: int | str,
        group_id: str,
        *,
        new_name: str | None = None,
        new_members: Sequence[str] | None = None,
        new_base_currency: str | None = None,
        payment_channel_id: Any = _UNSET,
        log_channel_id: Any = _UNSET,
        timestamp: datetime,
    ) -> tuple[bool, str]:
        """Edit group metadata, members, currency, and channels with strict $0 guards."""
        gid = str(guild_id)
        with self._lock:
            state = self.get_guild(gid)
            if not state.setup_complete or state.main_ledger is None:
                return False, _NOT_SET_UP_MSG

            group = state.groups.get(group_id)
            if group is None:
                return False, "Group not found."

            updates: dict[str, Any] = {}
            added_members: list[str] = []
            remove_members: list[str] = []

            if new_name is not None:
                target_name = new_name.strip().lower()
                if target_name != group.name:
                    if not is_valid_group_name(target_name):
                        return (
                            False,
                            f"Invalid or reserved group name '{new_name}'. Use 1-32 lowercase "
                            "letters, numbers, '_' or '-' (cannot be a reserved name).",
                        )
                    existing = state.get_group_by_name(target_name)
                    if existing is not None and existing.ledger_id != group.ledger_id:
                        return False, f"Group '{target_name}' already exists."
                    updates["name"] = target_name

            if new_base_currency is not None:
                target_currency = new_base_currency.strip().upper()
                if target_currency not in SUPPORTED_CURRENCY:
                    return False, f"Unsupported currency '{target_currency}'."
                if target_currency != group.base_currency:
                    if not group.all_balances_zero():
                        return (
                            False,
                            f"Cannot change base currency of group '{group.name}' from "
                            f"{group.base_currency} to {target_currency} while any balance is non-zero.",
                        )
                    updates["baseCurrency"] = target_currency

            if new_members is not None:
                normalized = list(
                    dict.fromkeys(
                        m.strip().lower()
                        for m in new_members
                        if isinstance(m, str) and m.strip()
                    )
                )
                if not normalized:
                    return (
                        False,
                        f"Group '{group.name}' must have at least 1 member. "
                        f"Run `!group delete {group.name}` to delete it.",
                    )
                unknown = [m for m in normalized if m not in state.users]
                if unknown:
                    return False, f"Unknown server user(s): {', '.join(unknown)}."

                current_records = group.records
                target_set = set(normalized)
                added_members = [m for m in normalized if m not in current_records]
                remove_members = [m for m in current_records if m not in target_set]

                nonzero_removed = [
                    m for m in remove_members if current_records[m] != 0.0
                ]
                if nonzero_removed:
                    details = ", ".join(
                        f"{m} ({current_records[m]} {group.base_currency})"
                        for m in nonzero_removed
                    )
                    return (
                        False,
                        f"Cannot remove member(s) with non-zero balance from group "
                        f"'{group.name}': {details}.",
                    )

                for member in added_members:
                    updates[f"balances.{member}"] = 0.0

            if payment_channel_id is not _UNSET:
                updates["paymentChannelId"] = (
                    int(payment_channel_id) if payment_channel_id is not None else None
                )
            if log_channel_id is not _UNSET:
                updates["logChannelId"] = (
                    int(log_channel_id) if log_channel_id is not None else None
                )

            if remove_members or "baseCurrency" in updates:
                if not self.sync_worker.flush(timeout=_FLUSH_TIMEOUT_SECONDS):
                    return False, _FLUSH_TIMEOUT_MSG
                if "baseCurrency" in updates and not group.all_balances_zero():
                    return (
                        False,
                        f"Cannot change base currency of group '{group.name}' from "
                        f"{group.base_currency} to {updates['baseCurrency']} while any balance is non-zero.",
                    )
                if remove_members:
                    post_flush_records = group.records
                    nonzero_removed = [
                        m
                        for m in remove_members
                        if post_flush_records.get(m, 0.0) != 0.0
                    ]
                    if nonzero_removed:
                        details = ", ".join(
                            f"{m} ({post_flush_records[m]} {group.base_currency})"
                            for m in nonzero_removed
                        )
                        return (
                            False,
                            f"Cannot remove member(s) with non-zero balance from group "
                            f"'{group.name}': {details}.",
                        )

            updates["updatedAt"] = timestamp.astimezone(TIMEZONE)
            self._get_repo().update_guild_ledger(
                gid, group_id, updates, remove_members=remove_members
            )

            if "name" in updates:
                group.name = updates["name"]
            if "baseCurrency" in updates:
                group.base_currency = updates["baseCurrency"]
            if payment_channel_id is not _UNSET:
                group.payment_channel_id = updates["paymentChannelId"]
            if log_channel_id is not _UNSET:
                group.log_channel_id = updates["logChannelId"]
            if remove_members:
                group.remove_members(remove_members)
            if added_members:
                group.add_members(added_members)

            return True, f"Updated group '{group.name}'."

    def leave_group(
        self,
        guild_id: int | str,
        group_id: str,
        username: str,
        timestamp: datetime,
    ) -> tuple[bool, str]:
        """Remove ``username`` from a custom group if their balance is 0.0 and not last member."""
        gid = str(guild_id)
        with self._lock:
            state = self.get_guild(gid)
            if not state.setup_complete or state.main_ledger is None:
                return False, _NOT_SET_UP_MSG

            group = state.groups.get(group_id)
            if group is None:
                return False, "Group not found."

            uname = (username or "").strip().lower()
            if not group.has_member(uname):
                return False, f"You are not a member of group '{group.name}'."

            if group.member_balance(uname) != 0.0:
                bal = group.member_balance(uname)
                return (
                    False,
                    f"Cannot leave group '{group.name}': your balance is non-zero "
                    f"({bal} {group.base_currency}).",
                )

            if len(group.users) <= 1:
                return (
                    False,
                    f"Cannot leave group '{group.name}': you are the last remaining member. "
                    f"Run `!group delete {group.name}` instead.",
                )

            if not self.sync_worker.flush(timeout=_FLUSH_TIMEOUT_SECONDS):
                return False, _FLUSH_TIMEOUT_MSG

            if not group.has_member(uname):
                return False, f"You are not a member of group '{group.name}'."
            if group.member_balance(uname) != 0.0:
                bal = group.member_balance(uname)
                return (
                    False,
                    f"Cannot leave group '{group.name}': your balance is non-zero "
                    f"({bal} {group.base_currency}).",
                )
            if len(group.users) <= 1:
                return (
                    False,
                    f"Cannot leave group '{group.name}': you are the last remaining member. "
                    f"Run `!group delete {group.name}` instead.",
                )

            self._get_repo().update_guild_ledger(
                gid,
                group_id,
                {"updatedAt": timestamp.astimezone(TIMEZONE)},
                remove_members=[uname],
            )
            group.remove_members([uname])
            return True, f"Left group '{group.name}'."

    def delete_group(
        self,
        guild_id: int | str,
        group_id: str,
    ) -> tuple[bool, str]:
        """Delete a custom group if every member balance is strictly 0.0."""
        gid = str(guild_id)
        with self._lock:
            state = self.get_guild(gid)
            if not state.setup_complete or state.main_ledger is None:
                return False, _NOT_SET_UP_MSG

            group = state.groups.get(group_id)
            if group is None:
                return False, "Group not found."

            nonzero = [(u, bal) for u, bal in group.records.items() if bal != 0.0]
            if nonzero:
                details = ", ".join(
                    f"{u} ({bal} {group.base_currency})" for u, bal in nonzero
                )
                return (
                    False,
                    f"Cannot delete group '{group.name}': non-zero balances remain for {details}.",
                )

            if not self.sync_worker.flush(timeout=_FLUSH_TIMEOUT_SECONDS):
                return False, _FLUSH_TIMEOUT_MSG

            nonzero = [(u, bal) for u, bal in group.records.items() if bal != 0.0]
            if nonzero:
                details = ", ".join(
                    f"{u} ({bal} {group.base_currency})" for u, bal in nonzero
                )
                return (
                    False,
                    f"Cannot delete group '{group.name}': non-zero balances remain for {details}.",
                )

            self._get_repo().delete_guild_ledger(gid, group_id)
            del state.groups[group_id]
            return True, f"Deleted group '{group.name}'."

    def refetch_ledger(
        self,
        guild_id: int | str,
        ledger_id: str,
    ) -> dict[str, float] | None:
        """Reload a single ledger's balances (and metadata) from Firestore into memory."""
        gid = str(guild_id)
        with self._lock:
            state = self.get_guild(gid)
            ledger = state.get_ledger(ledger_id)
            if ledger is None:
                return None

            version_before = ledger.mutation_version
            if not self.sync_worker.flush(timeout=_FLUSH_TIMEOUT_SECONDS):
                return None

            doc = self._get_repo().get_guild_ledger(gid, ledger_id)
            if not isinstance(doc, Mapping):
                return None

            raw_balances = doc.get("balances")
            balances = raw_balances if isinstance(raw_balances, Mapping) else {}
            if not ledger.replace_records(balances, expected_version=version_before):
                return None
            if doc.get("baseCurrency"):
                ledger.base_currency = str(doc["baseCurrency"]).upper()
            if doc.get("name"):
                ledger.name = str(doc["name"])
            if "paymentChannelId" in doc:
                pay_ch = doc["paymentChannelId"]
                ledger.payment_channel_id = int(pay_ch) if pay_ch is not None else None
            if "logChannelId" in doc:
                log_ch = doc["logChannelId"]
                ledger.log_channel_id = int(log_ch) if log_ch is not None else None
            return ledger.records

    def validate_undo_target(
        self,
        guild_id: int | str,
        ledger_id: str,
        usernames: Sequence[str],
    ) -> PaymentLedger | None:
        """Verify target ledger and all involved usernames still exist before Undo."""
        gid = str(guild_id)
        with self._lock:
            state = self.get_guild(gid)
            ledger = state.get_ledger(ledger_id)
            if ledger is None:
                return None
            if any(not ledger.has_member(u) for u in usernames):
                return None
            return ledger
