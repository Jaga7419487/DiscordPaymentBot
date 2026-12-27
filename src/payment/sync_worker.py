from __future__ import annotations

import queue
import threading
from collections.abc import Callable
from typing import Any

from config_logger import get_logger

logger = get_logger(__name__)


class SyncWorker:
    """Single process-wide FIFO background worker persisting ledger balance writes."""

    def __init__(
        self,
        repo: Any = None,
        *,
        repo_getter: Callable[[], Any] | None = None,
    ) -> None:
        self._repo = repo
        self._repo_getter = repo_getter
        self._queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        self._worker_thread: threading.Thread | None = None
        self._stop_requested: bool = False
        self._lifecycle_lock = threading.Lock()

    def _get_repo(self) -> Any:
        if self._repo is not None:
            return self._repo
        if self._repo_getter is not None:
            return self._repo_getter()
        from firebase_manager import get_firebase_manager

        return get_firebase_manager()

    @property
    def is_alive(self) -> bool:
        """Return True if the background worker thread is currently alive."""
        worker = self._worker_thread
        return worker is not None and worker.is_alive()

    def start(self) -> None:
        """Start the background Firestore sync worker thread (idempotent)."""
        with self._lifecycle_lock:
            if self._worker_thread is None or not self._worker_thread.is_alive():
                self._stop_requested = False
                self._worker_thread = threading.Thread(
                    target=self._run,
                    name="payment-sync-worker",
                    daemon=False,
                )
                self._worker_thread.start()

    def stop(self, timeout: float | None = None) -> None:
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

    def enqueue(self, task: dict[str, Any]) -> None:
        """Enqueue a persistence task for FIFO execution on the worker thread."""
        self._queue.put(task)

    def flush(self, timeout: float | None = None) -> bool:
        """Wait until all previously enqueued tasks finish executing.

        Returns ``True`` immediately if the worker thread is not alive.
        """
        with self._lifecycle_lock:
            worker = self._worker_thread
            if worker is None or not worker.is_alive():
                return True
            if self._stop_requested:
                stopping_worker = worker
                event = None
            else:
                stopping_worker = None
                event = threading.Event()
                self._queue.put({"type": "__flush__", "event": event})
        if stopping_worker is not None:
            stopping_worker.join(timeout=timeout)
            return not stopping_worker.is_alive()
        assert event is not None
        return event.wait(timeout=timeout)

    def _run(self) -> None:
        while True:
            task = self._queue.get()
            try:
                if task is None:
                    return
                task_type = task.get("type")
                if task_type == "__flush__":
                    continue

                repo = self._get_repo()
                match task_type:
                    case "update_balances":
                        repo.update_ledger_balances(
                            task["guild_id"],
                            task["ledger_id"],
                            task["balances"],
                            task["timestamp"],
                        )
                    case "create":
                        repo.create_user(task["user"], task["timestamp"])
                    case "delete":
                        repo.delete_user(task["user"])
                    case "payment":
                        repo.update_user_balance(
                            task["user"], task["balance"], task["timestamp"]
                        )
                    case _:
                        logger.warning("Unknown sync worker task type: %r", task)
            except Exception:
                logger.exception("Failed to process sync worker task: %r", task)
            finally:
                try:
                    if isinstance(task, dict) and task.get("type") == "__flush__":
                        event = task.get("event")
                        if event is not None:
                            event.set()
                finally:
                    self._queue.task_done()
