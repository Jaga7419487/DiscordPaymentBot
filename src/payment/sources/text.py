from __future__ import annotations

from typing import Any

from constants import UNIFIED_CURRENCY
from payment.models import AcquireResult, PaymentDraft
from payment.parsing import parse_payment_cmd


class TextSource:
    """Acquire one or more PaymentDrafts from single-line or multi-line !pm text."""

    def __init__(
        self,
        ledger: Any,
        *,
        base_currency: str | None = None,
    ) -> None:
        self.ledger = ledger
        self.base_currency = base_currency

    async def acquire(
        self,
        ctx: Any,
        *,
        prev_draft: PaymentDraft | None = None,
        content_override: str | None = None,
    ) -> AcquireResult:
        del prev_draft
        valid_users = self.ledger.users
        effective_base_currency = self.base_currency or getattr(
            self.ledger, "base_currency", UNIFIED_CURRENCY
        )
        ledger_id = getattr(self.ledger, "ledger_id", "main")
        content = (
            content_override if content_override is not None else ctx.message.content
        )

        drafts: list[PaymentDraft] = []
        errors: list[str] = []

        for line_no, raw_line in enumerate(content.split("\n"), start=1):
            tokens = raw_line.strip().lower().split()
            if line_no == 1 and tokens and tokens[0] == "!pm":
                tokens = tokens[1:]
            if not tokens:
                continue
            if len(tokens) < 4:
                errors.append(
                    f"-# Line {line_no}: Invalid format (expected: <payers> owe/payback <payee> <amount>)"
                )
                continue

            result = parse_payment_cmd(
                tokens, valid_users, base_currency=effective_base_currency
            )
            if isinstance(result, str):
                errors.append(f"-# Line {line_no}: {result}")
            else:
                result.ledger_id = ledger_id
                drafts.append(result)

        return AcquireResult(drafts=drafts, errors=errors, allows_edit=False)
