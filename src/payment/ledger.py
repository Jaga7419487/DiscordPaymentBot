from __future__ import annotations

import queue
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from config_logger import get_logger
from constants import ROUND_OFF_DP, UNIFIED_CURRENCY
from payment.formatting import format_balance_summary
from payment.sync_worker import SyncWorker
from utils import B

logger = get_logger(__name__)


class PaymentLedger:
    """Stateful balance ledger owning user records, transfer math, and Firestore sync."""

    def __init__(
        self,
        repo: Any = None,
        *,
        initial_records: Mapping[str, float] | None = None,
        guild_id: str | None = None,
        ledger_id: str = "main",
        name: str = "server",
        is_main: bool = True,
        base_currency: str = UNIFIED_CURRENCY,
        payment_channel_id: int | None = None,
        log_channel_id: int | None = None,
        sync_worker: SyncWorker | None = None,
    ) -> None:
        self._repo = repo
        self.guild_id: str | None = str(guild_id) if guild_id is not None else None
        self.ledger_id: str = ledger_id
        self.name: str = name
        self.is_main: bool = is_main
        self.base_currency: str = base_currency
        self.payment_channel_id: int | None = payment_channel_id
        self.log_channel_id: int | None = log_channel_id
        self._sync_worker: SyncWorker | None = sync_worker
        self._records_lock = threading.RLock()
        self._mutation_version: int = 0
        self._payment_records: dict[str, float] = (
            {user: float(bal) for user, bal in initial_records.items()}
            if initial_records is not None
            else {}
        )
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._worker_thread: threading.Thread | None = None
        self._stop_requested: bool = False
        self._lifecycle_lock = threading.Lock()

    def _get_repo(self) -> Any:
        if self._repo is not None:
            return self._repo
        from firebase_manager import get_firebase_manager

        return get_firebase_manager()

    @property
    def mutation_version(self) -> int:
        """Return the monotonic mutation counter incremented on balance/membership mutations."""
        with self._records_lock:
            return self._mutation_version

    @property
    def records(self) -> dict[str, float]:
        """Return a shallow copy of the current in-memory balance mapping."""
        with self._records_lock:
            return dict(self._payment_records)

    @property
    def users(self) -> list[str]:
        """Return the current list of known usernames dynamically."""
        with self._records_lock:
            return list(self._payment_records.keys())

    def all_balances_zero(self) -> bool:
        """Return True iff every member balance in this ledger is strictly 0.0."""
        with self._records_lock:
            return all(balance == 0.0 for balance in self._payment_records.values())

    def has_member(self, name: str) -> bool:
        """Return True if ``name`` is a member of this ledger."""
        with self._records_lock:
            return name in self._payment_records

    def member_balance(self, name: str) -> float:
        """Return the current balance for ``name``."""
        with self._records_lock:
            return self._payment_records[name]

    def add_members(self, names: Sequence[str]) -> None:
        """Atomically add members with 0.0 balance without clobbering concurrent transfers."""
        with self._records_lock:
            changed = False
            for name in names:
                if name not in self._payment_records:
                    self._payment_records[name] = 0.0
                    changed = True
            if changed:
                self._mutation_version += 1

    def remove_members(self, names: Sequence[str]) -> None:
        """Atomically remove members without clobbering concurrent transfers on other members."""
        with self._records_lock:
            changed = False
            for name in names:
                if name in self._payment_records:
                    del self._payment_records[name]
                    changed = True
            if changed:
                self._mutation_version += 1

    def replace_records(
        self,
        records: Mapping[str, float],
        *,
        expected_version: int | None = None,
    ) -> bool:
        """Replace in-memory balances with a shallow float copy of ``records``.

        If ``expected_version`` is provided and differs from ``mutation_version``,
        skips the replacement and returns ``False``.
        """
        with self._records_lock:
            if (
                expected_version is not None
                and self._mutation_version != expected_version
            ):
                return False
            self._payment_records = {user: float(bal) for user, bal in records.items()}
            return True

    def load(self) -> dict[str, float]:
        """Load balances from the backing repository into memory."""
        repo = self._get_repo()
        if self.guild_id is not None:
            doc = repo.get_guild_ledger(self.guild_id, self.ledger_id)
            raw_balances = doc.get("balances") if isinstance(doc, Mapping) else None
            balances = raw_balances if isinstance(raw_balances, Mapping) else {}
            with self._records_lock:
                self._payment_records = {
                    user: float(bal) for user, bal in balances.items()
                }
        else:
            fetched = repo.fetch_payment_list() or {}
            with self._records_lock:
                self._payment_records = {
                    user: float(bal) for user, bal in fetched.items()
                }
        return self.records

    def refetch(self) -> dict[str, float]:
        """Re-fetch balances from the backing repository into memory."""
        return self.load()

    def start_worker(self) -> None:
        """Start the standalone background Firestore sync worker thread (idempotent).

        No-op when a shared ``SyncWorker`` is attached.
        """
        if self._sync_worker is not None:
            return
        with self._lifecycle_lock:
            if self._worker_thread is None or not self._worker_thread.is_alive():
                self._stop_requested = False
                self._worker_thread = threading.Thread(
                    target=self._firebase_worker,
                    name="payment-ledger-worker",
                    daemon=False,
                )
                self._worker_thread.start()

    def stop_worker(self, timeout: float | None = None) -> None:
        """Drain queued sync tasks and stop the standalone worker thread (idempotent).

        No-op when a shared ``SyncWorker`` is attached.
        """
        if self._sync_worker is not None:
            return
        with self._lifecycle_lock:
            worker = self._worker_thread
            if worker is None:
                return
            if worker.is_alive():
                if not self._stop_requested:
                    self._queue.put(None)
                    self._stop_requested = True
                worker.join(timeout=timeout)
            if not worker.is_alive():
                self._worker_thread = None
                self._stop_requested = False

    def _firebase_worker(self) -> None:
        while True:
            task = self._queue.get()
            try:
                if task is None:
                    return
                repo = self._get_repo()
                match task["type"]:
                    case "create":
                        repo.create_user(task["user"], task["timestamp"])
                    case "delete":
                        repo.delete_user(task["user"])
                    case "payment":
                        repo.update_user_balance(
                            task["user"], task["balance"], task["timestamp"]
                        )
                    case _:
                        logger.warning("Unknown ledger sync task type: %r", task)
            except Exception:
                logger.exception("Failed to process ledger sync task: %r", task)
            finally:
                self._queue.task_done()

    def format_records(
        self,
        author_id: int | None = None,
        *,
        user_discord_map: Mapping[str, str | None] | None = None,
    ) -> str:
        """Format current balances for Discord display."""
        title = (
            f"Server ({self.base_currency})"
            if self.is_main
            else f"Group: {self.name} ({self.base_currency})"
        )
        return format_balance_summary(
            self.records,
            author_id=author_id,
            user_discord_map=user_discord_map,
            title=title,
            base_currency=self.base_currency,
        )

    def _synchronize_payment_records(
        self, users: list[str], timestamp: datetime
    ) -> None:
        if self._sync_worker is not None:
            unique_users = list(dict.fromkeys(users))
            self._sync_worker.enqueue(
                {
                    "type": "update_balances",
                    "guild_id": self.guild_id,
                    "ledger_id": self.ledger_id,
                    "balances": {
                        user: self._payment_records[user] for user in unique_users
                    },
                    "timestamp": timestamp,
                }
            )
            return

        for user in users:
            self._queue.put(
                {
                    "type": "payment",
                    "user": user,
                    "balance": self._payment_records[user],
                    "timestamp": timestamp,
                }
            )

    def apply_transfer(
        self,
        ppl_to_pay: str,
        ppl_get_paid: str,
        amount: float,
        timestamp: datetime,
    ) -> str:
        """Apply a payment transfer in memory, enqueue balance sync, and return diff prose."""

        def owe(person_to_pay: str | None, person_get_paid: str | None) -> str:
            """Performs a single owe operation between two persons."""
            if person_to_pay == person_get_paid:
                return ""
            if person_to_pay is None:
                target = person_get_paid
                add = True
            elif person_get_paid is None:
                target = person_to_pay
                add = False
            else:
                raise Exception("Core logic error????????????")  # should not happen

            assert target is not None
            original = self._payment_records[target]
            current = round(
                original + amount if add else original - amount, ROUND_OFF_DP
            )
            self._payment_records[target] = current

            p = original > 0  # originally positive
            p0 = original == 0  # originally zero
            c = current > 0  # currently positive
            c0 = current == 0  # currently zero

            original = abs(original)
            current = abs(current)

            if p and c0:
                return f"-# {B(target)} should receive ${original} → {B(target)} doesn't need to pay\n"
            elif not p and c0:
                return f"-# {B(target)} needs to pay ${original} → {B(target)} doesn't need to pay\n"
            elif p0 and c:
                return f"-# {B(target)} should receive ${current} (new record)\n"
            elif p0 and not c:
                return f"-# {B(target)} needs to pay ${current} (new record)\n"
            elif p and c:
                return f"-# {B(target)} should receive: ${original} → ${current}\n"
            elif not p and c:
                return f"-# {B(target)} needs to pay ${original} → {B(target)} should receive ${current}\n"
            elif p and not c:
                return f"-# {B(target)} should receive ${original} → {B(target)} needs to pay ${current}\n"
            else:
                return f"-# {B(target)} needs to pay: ${original} → ${current}\n"

        pay_list = ppl_to_pay.split(",")
        paid_list = ppl_get_paid.split(",")
        with self._records_lock:
            if any(
                person not in self._payment_records for person in pay_list + paid_list
            ):
                return B("ERROR: Person not found")

            update = ""
            for each_to_pay in pay_list:
                for each_get_paid in paid_list:
                    update += owe(each_to_pay, None) + owe(None, each_get_paid)
                    update += "\n" if len(paid_list) > 1 else ""
                update += "\n" if len(pay_list) > 1 else ""
            self._mutation_version += 1
            self._synchronize_payment_records(pay_list + paid_list, timestamp)
        return update

    def create_user(self, name: str, timestamp: datetime) -> tuple[bool, str]:
        """Create a new user with zero balance and enqueue persistence."""
        with self._records_lock:
            if name in self._payment_records:
                return False, f"**Failed to create {name}!**\nPerson already exists."

            self._payment_records[name] = 0.0
            self._mutation_version += 1
            task = {
                "type": "create",
                "user": name,
                "timestamp": timestamp,
            }
            if self._sync_worker is not None:
                self._sync_worker.enqueue(task)
            else:
                self._queue.put(task)
            summary = self.format_records()
        return True, f"### Person {name} created!\n{summary}"

    def delete_user(self, name: str) -> tuple[bool, str]:
        """Delete an existing user with zero balance and enqueue deletion."""
        with self._records_lock:
            if name not in self._payment_records:
                return False, f"**Failed to delete {name}!**\nPerson does not exist."

            if self._payment_records[name] != 0.0:
                return (
                    False,
                    f"**Failed to delete {name}!**\nPerson has debts, cannot be deleted.",
                )

            del self._payment_records[name]
            self._mutation_version += 1
            task = {
                "type": "delete",
                "user": name,
            }
            if self._sync_worker is not None:
                self._sync_worker.enqueue(task)
            else:
                self._queue.put(task)
            summary = self.format_records()
        return True, f"### Person {name} deleted!\n{summary}"
