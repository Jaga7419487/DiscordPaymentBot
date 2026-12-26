from __future__ import annotations

from typing import Literal

from payment.models import PaymentDraft

SourceKind = Literal["text", "image", "ui"]


def classify(
    content: str,
    *,
    has_image: bool = False,
    prev_draft: PaymentDraft | None = None,
) -> SourceKind:
    """Classify a !pm message into text, image, or ui input mode."""
    if prev_draft is not None:
        return "ui"

    for idx, raw_line in enumerate(content.split("\n")):
        tokens = raw_line.strip().lower().split()
        if idx == 0 and tokens and tokens[0] == "!pm":
            tokens = tokens[1:]
        if len(tokens) >= 4:
            return "text"

    if has_image:
        return "image"
    return "ui"


def extract_title_hint(content: str) -> str:
    """Extract the optional title hint following `!pm`."""
    parts = content.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""
