from __future__ import annotations

import queue
import threading
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from config_logger import get_logger
from constants import ROUND_OFF_DP
from payment.formatting import format_balance_summary
from utils import B

logger = get_logger(__name__)


class PaymentLedger:
    """Stateful balance ledger owning user records, transfer math, and Firestore sync worker."""

    def __init__(
        self,
        repo: Any = None,
        *,
        initial_records: Mapping[str, float] | None = None,
    ) -> None:
        self._repo = repo
        self._payment_records: dict[str, float] = (
            dict(initial_records) if initial_records is not None else {}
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
    def records(self) -> dict[str, float]:
        """Return a shallow copy of the current in-memory balance mapping."""
        return dict(self._payment_records)

    @property
    def users(self) -> list[str]:
        """Return the current list of known usernames dynamically."""
        return list(self._payment_records.keys())

    def load(self) -> dict[str, float]:
        """Load balances from the backing repository into memory."""
        self._payment_records = dict(self._get_repo().fetch_payment_list())
        return self.records

    def refetch(self) -> dict[str, float]:
        """Re-fetch balances from the backing repository into memory."""
        return self.load()

    def start_worker(self) -> None:
        """Start the background Firestore sync worker thread (idempotent)."""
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
        """Drain queued sync tasks and stop the background worker thread (idempotent)."""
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

    def format_records(self, author_id: int | None = None) -> str:
        """Format current balances for Discord display."""
        return format_balance_summary(self._payment_records, author_id=author_id)

    def _synchronize_payment_records(
        self, users: list[str], timestamp: datetime
    ) -> None:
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
        if any(person not in self._payment_records for person in pay_list + paid_list):
            return B("ERROR: Person not found")

        update = ""
        for each_to_pay in pay_list:
            for each_get_paid in paid_list:
                update += owe(each_to_pay, None) + owe(None, each_get_paid)
                update += "\n" if len(paid_list) > 1 else ""
            update += "\n" if len(pay_list) > 1 else ""
        self._synchronize_payment_records(pay_list + paid_list, timestamp)
        return update

    def create_user(self, name: str, timestamp: datetime) -> tuple[bool, str]:
        """Create a new user with zero balance and enqueue persistence."""
        if name in self._payment_records:
            return False, f"**Failed to create {name}!**\nPerson already exists."

        self._payment_records[name] = 0.0
        self._queue.put(
            {
                "type": "create",
                "user": name,
                "timestamp": timestamp,
            }
        )
        return True, f"### Person {name} created!\n{self.format_records()}"

    def delete_user(self, name: str) -> tuple[bool, str]:
        """Delete an existing user with zero balance and enqueue deletion."""
        if name not in self._payment_records:
            return False, f"**Failed to delete {name}!**\nPerson does not exist."

        if self._payment_records[name] != 0.0:
            return (
                False,
                f"**Failed to delete {name}!**\nPerson has debts, cannot be deleted.",
            )

        del self._payment_records[name]
        self._queue.put(
            {
                "type": "delete",
                "user": name,
            }
        )
        return True, f"### Person {name} deleted!\n{self.format_records()}"
