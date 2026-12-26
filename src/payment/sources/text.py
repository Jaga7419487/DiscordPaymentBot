from __future__ import annotations

from typing import Any

from payment.models import AcquireResult, PaymentDraft
from payment.parsing import parse_payment_cmd


class TextSource:
    """Acquire one or more PaymentDrafts from single-line or multi-line !pm text."""

    def __init__(self, ledger: Any) -> None:
        self.ledger = ledger

    async def acquire(
        self,
        ctx: Any,
        *,
        prev_draft: PaymentDraft | None = None,
    ) -> AcquireResult:
        valid_users = self.ledger.users
        drafts: list[PaymentDraft] = []
        errors: list[str] = []

        for line_no, raw_line in enumerate(ctx.message.content.split("\n"), start=1):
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

            result = parse_payment_cmd(tokens, valid_users)
            if isinstance(result, str):
                errors.append(f"-# Line {line_no}: {result}")
            else:
                drafts.append(result)

        return AcquireResult(drafts=drafts, errors=errors, allows_edit=False)
