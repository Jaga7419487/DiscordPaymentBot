from __future__ import annotations

from typing import Literal

from payment.models import PaymentDraft

SourceKind = Literal["text", "image", "audio", "ui"]


def classify(
    content: str,
    *,
    has_image: bool = False,
    has_audio: bool = False,
    prev_draft: PaymentDraft | None = None,
) -> SourceKind:
    """Classify a !pm message into text, image, audio, or ui input mode."""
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
    if has_audio:
        return "audio"
    return "ui"


def extract_group_flag(content: str) -> tuple[str | None, str, str | None]:
    """Extract an optional leading `-g <target>` flag on line 1 after `!pm`.

    Returns `(target, stripped_content, error)`.
    """
    lines = content.split("\n", 1)
    first_line = lines[0]
    rest = lines[1] if len(lines) > 1 else None
    tokens = first_line.split()
    if len(tokens) >= 2 and tokens[0].lower() == "!pm" and tokens[1].lower() == "-g":
        if len(tokens) < 3:
            return (
                None,
                content,
                "Please specify a group name after -g (e.g. -g japan or -g server).",
            )
        target = tokens[2].lower()
        new_first_line = " ".join([tokens[0], *tokens[3:]])
        stripped_content = (
            f"{new_first_line}\n{rest}" if rest is not None else new_first_line
        )
        return target, stripped_content, None
    return None, content, None


def extract_title_hint(content: str) -> str:
    """Extract the optional title hint following `!pm`."""
    parts = content.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""
