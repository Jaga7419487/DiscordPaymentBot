import json
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal

import firebase_admin
from firebase_admin import credentials, firestore
from google.cloud.firestore_v1.base_query import FieldFilter

from constants import FIREBASE_KEY, FIREBASE_KEY_PATH, TIMEZONE

RecordType = Literal["expense", "income"]

_app_init_lock = threading.Lock()


class FirebaseManager:
    """Lazy, thread-safe wrapper around the Firestore client and collections."""

    def __init__(self, *, db=None) -> None:
        self._db = db
        self._init_lock = threading.Lock()

    def _ensure_db(self):
        if self._db is None:
            with self._init_lock:
                if self._db is None:
                    with _app_init_lock:
                        if not firebase_admin._apps:
                            with open(FIREBASE_KEY_PATH, "w") as f:
                                json.dump(FIREBASE_KEY, f, indent=2)
                            cred = credentials.Certificate(FIREBASE_KEY_PATH)
                            firebase_admin.initialize_app(cred)
                    self._db = firestore.client()
        return self._db

    @property
    def db(self):
        return self._ensure_db()

    @property
    def users_ref(self):
        return self.db.collection("users")

    @property
    def logs_ref(self):
        return self.db.collection("logs")

    @property
    def bot_ref(self):
        return self.db.collection("bot")

    @property
    def bookkeeping_ref(self):
        return self.db.collection("bookkeeping")

    @property
    def sessions_ref(self):
        return self.db.collection("sessions")

    @property
    def guilds_ref(self):
        return self.db.collection("guilds")

    def guild_ref(self, guild_id: str):
        return self.guilds_ref.document(str(guild_id))

    def guild_users_ref(self, guild_id: str):
        return self.guild_ref(guild_id).collection("users")

    def guild_ledgers_ref(self, guild_id: str):
        return self.guild_ref(guild_id).collection("ledgers")

    def guild_logs_ref(self, guild_id: str):
        return self.guild_ref(guild_id).collection("logs")

    def fetch_payment_list(self) -> dict:
        """
        Fetch all user balances from the Firestore users collection.

        Returns:
            dict: A mapping of user IDs to balances.
        """
        users = self.users_ref.stream()
        return {user.id: user.to_dict().get("balance", 0) for user in users}

    def update_user_balance(
        self, name: str, amount: float, timestamp: datetime
    ) -> None:
        """
        Update a user's balance in Firestore.

        Args:
            name: The name of the user to update.
            amount: The amount to update the balance by; can be negative.
            timestamp: The timestamp of the update.

        Returns:
            None.
        """
        self.users_ref.document(name).set(
            {
                "balance": amount,
                "lastUpdated": timestamp.astimezone(TIMEZONE),
            },
            merge=True,
        )

    def get_payment_logs(self, n: int):
        """
        Fetch the latest payment logs.

        Args:
            n: Number of latest payment logs to fetch.

        Returns:
            Iterable: The latest payment log documents.
        """
        latest_payment_logs = (
            self.logs_ref.where(filter=FieldFilter("type", "==", "payment"))
            .order_by("timestamp", direction=firestore.Query.DESCENDING)
            .limit(n)
            .stream()
        )
        return latest_payment_logs

    def get_logs(self, n: int, command_type: str | None = "payment") -> list[dict]:
        """
        Fetch logs with an optional type filter.

        Args:
            n: Number of latest logs to fetch.
            command_type: The log type to filter by.

        Returns:
            list[dict]: The latest logs of the requested type.
        """
        logs = self.logs_ref
        if command_type:
            logs = logs.where(filter=FieldFilter("type", "==", command_type))
        logs = (
            logs.order_by("timestamp", direction=firestore.Query.DESCENDING)
            .limit(n)
            .stream()
        )
        return [log.to_dict() for log in logs]

    def write_bot_log(self) -> None:
        self.bot_ref.add(
            {
                "startTime": datetime.now(TIMEZONE),
            }
        )

    def write_log(
        self,
        log_type: str,
        channel: str,
        entered_by: str,
        cmd: str,
        timestamp: datetime,
        **kwargs,
    ) -> firestore.DocumentReference:
        """
        Write a log document to Firestore.

        Args:
            log_type: The type of the log.
            channel: The channel where the log was created.
            entered_by: The user who entered the command.
            cmd: The command string.
            timestamp: The timestamp to store with the log.
            kwargs: Additional fields specific to the log type.

        Returns:
            firestore.DocumentReference: The created log reference.
        """
        log_data = {
            "type": log_type,
            "timestamp": timestamp.astimezone(TIMEZONE),
            "channel": channel,
            "enteredBy": entered_by,
            "command": cmd,
        }
        log_data.update(kwargs)
        return self.logs_ref.add(log_data)[1]

    def update_log(self, doc_ref: firestore.DocumentReference, **kwargs) -> None:
        """
        Update an existing log document.

        Args:
            doc_ref: The reference to the log document to update.
            kwargs: The fields to update in the log document.

        Returns:
            None.
        """
        doc_ref.update(kwargs)

    def create_user(self, name: str, timestamp: datetime) -> None:
        """
        Create a new user document in Firestore.

        Args:
            name: The name of the user to create.
            timestamp: The timestamp of the creation.

        Returns:
            None.
        """
        self.users_ref.document(name).set(
            {
                "balance": 0,
                "lastUpdated": timestamp.astimezone(TIMEZONE),
            }
        )

    def delete_user(self, name: str) -> None:
        """
        Delete a user document from Firestore.

        Args:
            name: The name of the user to delete.

        Returns:
            None.
        """
        user_ref = self.users_ref.document(name)
        if user_ref.get().exists:
            user_ref.delete()
        else:
            raise ValueError(f"User {name} does not exist.")

    def add_bookkeeping_record(
        self,
        username: str,
        record_type: RecordType,
        category: str,
        name: str,
        amount: float,
        timestamp: datetime,
    ) -> firestore.DocumentReference:
        """
        Add a bookkeeping record to Firestore.

        Args:
            username: The username for this record.
            record_type: The record type, either expense or income.
            category: The category of the record.
            name: The name or description of the record.
            amount: The amount.
            timestamp: The timestamp of the record.

        Returns:
            firestore.DocumentReference: The created bookkeeping record reference.
        """
        record_data = {
            "timestamp": timestamp.astimezone(TIMEZONE),
            "username": username,
            "type": record_type,
            "category": category,
            "name": name,
            "amount": amount,
        }
        return self.bookkeeping_ref.add(record_data)[1]

    def get_bookkeeping_records(
        self,
        n: int,
        record_type: RecordType | None = None,
        category: str | None = None,
    ) -> list[dict]:
        """
        Retrieve bookkeeping records with optional filters.

        Args:
            n: Number of records to retrieve.
            record_type: The record type to filter by.
            category: The category to filter by.

        Returns:
            list[dict]: The matching bookkeeping records.
        """
        query = self.bookkeeping_ref
        if record_type:
            query = query.where("type", "==", record_type)
        if category:
            query = query.where("category", "==", category)
        docs = query.limit(n).stream()
        return [doc.to_dict() for doc in docs]

    def load_guild(self, guild_id: str) -> dict | None:
        """
        Load a guild's config, users, and ledgers from Firestore.

        Args:
            guild_id: The Discord guild ID string.

        Returns:
            dict | None: ``{"config": dict, "users": dict, "ledgers": dict}`` or
            ``None`` if ``guilds/{guild_id}`` does not exist.
        """
        guild_snap = self.guild_ref(guild_id).get()
        if not guild_snap.exists:
            return None
        users = {
            doc.id: doc.to_dict()
            for doc in self.guild_users_ref(guild_id).stream()
        }
        ledgers = {
            doc.id: doc.to_dict()
            for doc in self.guild_ledgers_ref(guild_id).stream()
        }
        return {
            "config": guild_snap.to_dict(),
            "users": users,
            "ledgers": ledgers,
        }

    def save_guild_setup(
        self,
        guild_id: str,
        *,
        payment_channel_id: int,
        log_channel_id: int,
        base_currency: str,
        timestamp: datetime,
        initial_users: Mapping[str, str | None] | None = None,
        is_reconfigure: bool = False,
    ) -> None:
        """
        Atomically persist server setup or reconfiguration for a guild.

        On first setup (``is_reconfigure=False``), creates ``guilds/{guildId}``,
        ``ledgers/main``, and any ``initial_users``. On reconfigure
        (``is_reconfigure=True``), updates channel/currency settings and adds any
        new ``initial_users`` while preserving existing ``balances`` and ``active``.
        """
        ts = timestamp.astimezone(TIMEZONE)
        batch = self.db.batch()
        guild_doc_ref = self.guild_ref(guild_id)
        main_ledger_ref = self.guild_ledgers_ref(guild_id).document("main")

        if is_reconfigure:
            batch.set(
                guild_doc_ref,
                {
                    "setupComplete": True,
                    "updatedAt": ts,
                },
                merge=True,
            )
            main_updates: dict[str, object] = {
                "name": "server",
                "isMain": True,
                "baseCurrency": base_currency,
                "paymentChannelId": payment_channel_id,
                "logChannelId": log_channel_id,
                "updatedAt": ts,
            }
            if initial_users:
                for username in initial_users:
                    main_updates[f"balances.{username}"] = 0.0
            batch.update(main_ledger_ref, main_updates)
        else:
            batch.set(
                guild_doc_ref,
                {
                    "active": True,
                    "setupComplete": True,
                    "createdAt": ts,
                    "updatedAt": ts,
                },
            )
            initial_balances = {
                username: 0.0 for username in (initial_users or {})
            }
            batch.set(
                main_ledger_ref,
                {
                    "name": "server",
                    "isMain": True,
                    "baseCurrency": base_currency,
                    "paymentChannelId": payment_channel_id,
                    "logChannelId": log_channel_id,
                    "balances": initial_balances,
                    "createdAt": ts,
                    "updatedAt": ts,
                },
            )

        if initial_users:
            users_ref = self.guild_users_ref(guild_id)
            for username, discord_id in initial_users.items():
                batch.set(
                    users_ref.document(username),
                    {
                        "discordId": discord_id,
                        "createdAt": ts,
                        "updatedAt": ts,
                    },
                )

        batch.commit()

    def set_guild_active(
        self, guild_id: str, active: bool, timestamp: datetime
    ) -> None:
        """Toggle a guild's active/paused flag."""
        self.guild_ref(guild_id).update(
            {
                "active": active,
                "updatedAt": timestamp.astimezone(TIMEZONE),
            }
        )

    def create_guild_user_batch(
        self,
        guild_id: str,
        username: str,
        discord_id: str | None,
        timestamp: datetime,
    ) -> None:
        """Atomically create ``users/{username}`` and initialize ``balances.<username> = 0.0`` on ``ledgers/main``."""
        ts = timestamp.astimezone(TIMEZONE)
        batch = self.db.batch()
        batch.set(
            self.guild_users_ref(guild_id).document(username),
            {
                "discordId": discord_id,
                "createdAt": ts,
                "updatedAt": ts,
            },
        )
        batch.update(
            self.guild_ledgers_ref(guild_id).document("main"),
            {
                f"balances.{username}": 0.0,
                "updatedAt": ts,
            },
        )
        batch.commit()

    def delete_guild_user_batch(
        self,
        guild_id: str,
        username: str,
        group_ids: Sequence[str],
        timestamp: datetime,
    ) -> None:
        """Atomically delete ``users/{username}`` and remove ``balances.<username>`` from ``main`` and ``group_ids``."""
        ts = timestamp.astimezone(TIMEZONE)
        batch = self.db.batch()
        batch.delete(self.guild_users_ref(guild_id).document(username))
        ledgers_ref = self.guild_ledgers_ref(guild_id)
        for ledger_id in dict.fromkeys(["main", *group_ids]):
            batch.update(
                ledgers_ref.document(ledger_id),
                {
                    f"balances.{username}": firestore.DELETE_FIELD,
                    "updatedAt": ts,
                },
            )
        batch.commit()

    def update_guild_user_link(
        self,
        guild_id: str,
        username: str,
        discord_id: str | None,
        timestamp: datetime,
    ) -> None:
        """Update (or unlink with ``None``) a guild user's ``discordId``."""
        self.guild_users_ref(guild_id).document(username).update(
            {
                "discordId": discord_id,
                "updatedAt": timestamp.astimezone(TIMEZONE),
            }
        )

    def create_guild_ledger(
        self, guild_id: str, ledger_id: str, data: dict
    ) -> None:
        """Create a ledger document under ``guilds/{guildId}/ledgers/{ledgerId}``."""
        self.guild_ledgers_ref(guild_id).document(ledger_id).set(dict(data))

    def update_guild_ledger(
        self,
        guild_id: str,
        ledger_id: str,
        updates: dict,
        *,
        remove_members: Sequence[str] = (),
    ) -> None:
        """Update a guild ledger document and optionally delete removed member balance entries."""
        payload = dict(updates)
        for member in remove_members:
            payload[f"balances.{member}"] = firestore.DELETE_FIELD
        if not payload:
            return
        self.guild_ledgers_ref(guild_id).document(ledger_id).update(payload)

    def delete_guild_ledger(self, guild_id: str, ledger_id: str) -> None:
        """Delete a guild ledger document."""
        self.guild_ledgers_ref(guild_id).document(ledger_id).delete()

    def get_guild_ledger(self, guild_id: str, ledger_id: str) -> dict | None:
        """Return a guild ledger document dict, or ``None`` if it does not exist."""
        snap = self.guild_ledgers_ref(guild_id).document(ledger_id).get()
        if not snap.exists:
            return None
        return snap.to_dict()

    def update_ledger_balances(
        self,
        guild_id: str,
        ledger_id: str,
        balances: Mapping[str, float],
        timestamp: datetime,
    ) -> None:
        """Partially update individual ``balances.<user>`` entries and ``updatedAt`` on a guild ledger."""
        payload: dict[str, object] = {
            f"balances.{user}": float(bal) for user, bal in balances.items()
        }
        payload["updatedAt"] = timestamp.astimezone(TIMEZONE)
        self.guild_ledgers_ref(guild_id).document(ledger_id).update(payload)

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
        **kwargs,
    ) -> firestore.DocumentReference:
        """Write a log document under ``guilds/{guildId}/logs``."""
        log_data = {
            "type": log_type,
            "timestamp": timestamp.astimezone(TIMEZONE),
            "channel": channel,
            "channelId": channel_id,
            "ledgerId": ledger_id,
            "ledgerName": ledger_name,
            "enteredBy": entered_by,
            "command": cmd,
        }
        log_data.update(kwargs)
        return self.guild_logs_ref(guild_id).add(log_data)[1]

    def get_guild_logs(
        self,
        guild_id: str,
        n: int,
        *,
        ledger_id: str = "main",
        command_type: str | None = "payment",
    ) -> list[dict]:
        """Fetch latest guild logs filtered by ``ledgerId`` and optional ``type``."""
        query = self.guild_logs_ref(guild_id).where(
            filter=FieldFilter("ledgerId", "==", ledger_id)
        )
        if command_type:
            query = query.where(filter=FieldFilter("type", "==", command_type))
        docs = (
            query.order_by("timestamp", direction=firestore.Query.DESCENDING)
            .limit(n)
            .stream()
        )
        return [doc.to_dict() for doc in docs]


_default_manager = FirebaseManager()


def get_firebase_manager() -> FirebaseManager:
    """Return the process-wide lazy FirebaseManager singleton."""
    return _default_manager


def fetch_payment_list() -> dict:
    return get_firebase_manager().fetch_payment_list()


def update_user_balance(name: str, amount: float, timestamp: datetime) -> None:
    return get_firebase_manager().update_user_balance(name, amount, timestamp)


def get_payment_logs(n: int):
    return get_firebase_manager().get_payment_logs(n)


def get_logs(n: int, command_type: str | None = "payment") -> list[dict]:
    return get_firebase_manager().get_logs(n, command_type)


def write_bot_log() -> None:
    return get_firebase_manager().write_bot_log()


def write_log(
    log_type: str,
    channel: str,
    entered_by: str,
    cmd: str,
    timestamp: datetime,
    **kwargs,
) -> firestore.DocumentReference:
    return get_firebase_manager().write_log(
        log_type, channel, entered_by, cmd, timestamp, **kwargs
    )


def update_log(doc_ref: firestore.DocumentReference, **kwargs) -> None:
    return get_firebase_manager().update_log(doc_ref, **kwargs)


def create_user(name: str, timestamp: datetime) -> None:
    return get_firebase_manager().create_user(name, timestamp)


def delete_user(name: str) -> None:
    return get_firebase_manager().delete_user(name)


def add_bookkeeping_record(
    username: str,
    record_type: RecordType,
    category: str,
    name: str,
    amount: float,
    timestamp: datetime,
) -> firestore.DocumentReference:
    return get_firebase_manager().add_bookkeeping_record(
        username, record_type, category, name, amount, timestamp
    )


def get_bookkeeping_records(
    n: int,
    record_type: RecordType | None = None,
    category: str | None = None,
) -> list[dict]:
    return get_firebase_manager().get_bookkeeping_records(n, record_type, category)
