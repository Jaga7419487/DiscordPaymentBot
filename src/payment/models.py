from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from constants import UNIFIED_CURRENCY


@dataclass
class PaymentDraft:
    """One unapplied payment as entered by the user (before FX, surcharge, or swap)."""

    ppl_to_pay: str
    operation_owe: bool
    ppl_get_paid: str
    amount: float
    service_charge: bool
    currency: str
    reason: str
    ledger_id: str = "main"


@dataclass
class PreparedPayment:
    """A payment converted to unified currency and ready for ledger mutation."""

    draft: PaymentDraft | None
    payers: str
    payees: str
    operation_text: str
    actual_amount: float
    reason_text: str
    log_content: str


@dataclass
class AppliedPayment:
    """A PreparedPayment after balance mutation, carrying balance diff and log reference."""

    draft: PaymentDraft | None
    payers: str
    payees: str
    operation_text: str
    actual_amount: float
    reason_text: str
    log_content: str
    update: str
    log_ref: Any = None


@dataclass
class AcquireResult:
    """Output of a Discord !pm input source."""

    drafts: list[PaymentDraft]
    errors: list[str]
    allows_edit: bool
    cancelled: bool = False
    timed_out: bool = False
    handled: bool = False
    command_text_override: str | None = None


@dataclass
class BatchMetadata:
    """Metadata for executing and logging a batch of payments."""

    author_id: int
    author_name: str
    channel_label: str
    command_text: str
    timestamp: datetime
    source_message_id: int | None = None
    allows_edit: bool = False
    embed_image_url: str | None = None
    extra_log_fields: dict[str, Any] = field(default_factory=dict)
    guild_id: str | None = None
    ledger_id: str = "main"
    ledger_name: str = "server"
    is_main: bool = True
    base_currency: str = UNIFIED_CURRENCY
    log_channel_id: int | None = None
    channel_id: int | None = None
    user_discord_map: Mapping[str, str | None] | None = None
    main_payment_channel_id: int | None = None
    group_payment_channel_ids: tuple[int, ...] = ()
    embed_files: tuple[tuple[str, bytes], ...] = ()


@dataclass
class ExecutionResult:
    """Result returned by PaymentPipeline.execute_batch."""

    applied: list[AppliedPayment]
    warnings: list[str]
    undo_task: asyncio.Task | None = None
