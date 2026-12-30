from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
import inspect
import math
import os
import re
import time
from types import SimpleNamespace
from typing import Any, Literal

import httpx

from config_logger import get_logger
from constants import (
    LLM_TIMEOUT_SECONDS,
    ROUND_OFF_DP,
    SUPPORTED_CURRENCY,
    UNIFIED_CURRENCY,
)
from llm import (
    LLMConfigError,
    LLMError,
    PaymentParseExtraction,
    PaymentParseResult,
    parse_payment_input,
)
from payment.models import AcquireResult, PaymentDraft
from payment.parsing import MAX_AUDIO_BYTES, resolve_audio_mime_type
from payment.payment_ui import ConfirmBatchView, InputView
from payment.sources.ui import UISource
from utils import B

logger = get_logger(__name__)

_NO_USERS_MSG = (
    "No registered users in this ledger yet. "
    "Run !create <name> [@user] in the main payment channel first."
)

_MAX_REASON_CHARS = 120
_MAX_COMMAND_OVERRIDE_CHARS = 200
_MAX_HEARD_DISPLAY_CHARS = 220

_AUDIO_MIME_DEFAULT_EXTENSIONS: dict[str, str] = {
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/m4a": ".m4a",
    "audio/wav": ".wav",
    "audio/webm": ".webm",
    "audio/flac": ".flac",
    "audio/aac": ".aac",
}

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"AIza[0-9A-Za-z\-_]{16,}"),
    re.compile(r"sk-[A-Za-z0-9\-_]{10,}"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/]+=*"),
    re.compile(
        r"(?i)((?:\b(?:[A-Z0-9_]*_)?(?:api[_-]?key|token|secret|authorization|app_id)|\bkey)\s*[=:]\s*['\"]?)"
        r"[A-Za-z0-9\-._~+/=]{6,}['\"]?"
    ),
)

_SECRET_ENV_NAMES: tuple[str, ...] = (
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPEN_EXCHANGE_RATE_API_KEY",
    "BOT_KEY",
)


class AudioDownloadError(Exception):
    """Raised when downloading or validating a Discord audio attachment fails."""


@dataclass
class SanitizedEntry:
    """One sanitized LLM-parsed payment entry bound to a resolved target ledger."""

    ppl_to_pay: list[str]
    operation_owe: bool
    ppl_get_paid: str | None
    amount: float | None
    service_charge: bool
    currency: str
    reason: str
    ledger_id: str = "main"
    warnings: list[str] = field(default_factory=list)
    missing_fields: list[str] = field(default_factory=list)

    @property
    def is_complete(self) -> bool:
        return (
            bool(self.ppl_to_pay)
            and self.ppl_get_paid is not None
            and self.ppl_get_paid not in self.ppl_to_pay
            and self.amount is not None
            and self.amount > 0
        )

    def to_payment_draft(self) -> PaymentDraft:
        """Convert this sanitized entry into a PaymentDraft (complete or partial for InputView)."""
        return PaymentDraft(
            ppl_to_pay=",".join(self.ppl_to_pay) if self.ppl_to_pay else "???",
            operation_owe=self.operation_owe,
            ppl_get_paid=self.ppl_get_paid or "???",
            amount=float(self.amount) if self.amount is not None else 0.0,
            service_charge=bool(self.service_charge),
            currency=self.currency,
            reason=self.reason,
            ledger_id=self.ledger_id,
        )


@dataclass
class SanitizedBatch:
    """Sanitized result of an LLM PaymentParseExtraction against live ledger scope."""

    target_ledger: Any
    entries: list[SanitizedEntry] = field(default_factory=list)
    unmatched_group_name: str | None = None
    warnings: list[str] = field(default_factory=list)
    transcript: str = ""
    llm_notes: str = ""

    @property
    def valid_entries(self) -> list[SanitizedEntry]:
        return [entry for entry in self.entries if entry.is_complete]

    @property
    def incomplete_entries(self) -> list[SanitizedEntry]:
        return [entry for entry in self.entries if not entry.is_complete]


def _filter_supported_kwargs(
    callable_obj: Any, candidate_kwargs: dict[str, Any]
) -> dict[str, Any]:
    try:
        params = inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(candidate_kwargs)
    return {key: val for key, val in candidate_kwargs.items() if key in params}


def _sanitize_secret_text(text: str) -> str:
    sanitized = text
    for env_name in _SECRET_ENV_NAMES:
        secret_val = (os.getenv(env_name) or "").strip()
        if secret_val and secret_val in sanitized:
            sanitized = sanitized.replace(secret_val, "[REDACTED]")
    for pattern in _SECRET_PATTERNS:
        if pattern.groups >= 1:
            sanitized = pattern.sub(r"\1[REDACTED]", sanitized)
        else:
            sanitized = pattern.sub("[REDACTED]", sanitized)
    return sanitized


def _format_size_limit_error(max_bytes: int) -> str:
    if max_bytes == MAX_AUDIO_BYTES:
        return "Audio file is too large (max 15 MB)."
    if max_bytes >= 1024 * 1024 and max_bytes % (1024 * 1024) == 0:
        return f"Audio file is too large (max {max_bytes // (1024 * 1024)} MB)."
    return f"Audio file is too large (max {max_bytes} bytes)."


def _get_header_ci(headers: Any, name: str) -> str | None:
    if headers is None:
        return None
    if hasattr(headers, "get"):
        direct = headers.get(name)
        if direct is not None:
            return str(direct)
    if hasattr(headers, "items"):
        target = name.lower()
        for key, val in headers.items():
            if str(key).lower() == target and val is not None:
                return str(val)
    return None


async def download_audio_attachment(
    attachment: Any,
    *,
    timeout_seconds: float,
    max_bytes: int = MAX_AUDIO_BYTES,
    http_client_factory: Any = httpx.AsyncClient,
) -> tuple[bytes, str, str]:
    """Download and validate an audio attachment under strict byte and timeout caps.

    Returns ``(audio_bytes, mime_type, filename)``.
    """
    if max_bytes <= 0:
        raise ValueError("max_bytes must be a positive integer.")

    size = getattr(attachment, "size", None)
    if isinstance(size, int) and not isinstance(size, bool) and size > max_bytes:
        raise AudioDownloadError(_format_size_limit_error(max_bytes))

    url = getattr(attachment, "url", None)
    if not isinstance(url, str) or not url.strip():
        raise AudioDownloadError("Audio attachment has no downloadable URL.")

    if not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
        raise AudioDownloadError("Timed out downloading audio attachment.")

    attachment_ct = getattr(attachment, "content_type", None)
    raw_filename = getattr(attachment, "filename", None)
    clean_filename = (
        os.path.basename(raw_filename.strip())
        if isinstance(raw_filename, str) and raw_filename.strip()
        else ""
    )

    async def _stream_download() -> tuple[bytes, str | None]:
        async with http_client_factory(
            timeout=timeout_seconds, follow_redirects=True
        ) as client:
            async with client.stream("GET", url) as response:
                response.raise_for_status()
                content_length_raw = _get_header_ci(response.headers, "content-length")
                if content_length_raw is not None:
                    try:
                        if int(content_length_raw.strip()) > max_bytes:
                            raise AudioDownloadError(
                                _format_size_limit_error(max_bytes)
                            )
                    except ValueError:
                        pass

                buf = bytearray()
                async for chunk in response.aiter_bytes():
                    if not chunk:
                        continue
                    if len(buf) + len(chunk) > max_bytes:
                        raise AudioDownloadError(_format_size_limit_error(max_bytes))
                    buf.extend(chunk)
                response_ct = _get_header_ci(response.headers, "content-type")
                return bytes(buf), response_ct

    try:
        audio_bytes, response_ct = await asyncio.wait_for(
            _stream_download(), timeout=timeout_seconds
        )
    except AudioDownloadError:
        raise
    except (asyncio.TimeoutError, httpx.TimeoutException):
        raise AudioDownloadError("Timed out downloading audio attachment.") from None
    except httpx.HTTPStatusError as exc:
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status is not None:
            raise AudioDownloadError(
                f"Failed to download audio attachment (HTTP {status})."
            ) from None
        raise AudioDownloadError("Failed to download audio attachment.") from None
    except httpx.HTTPError:
        raise AudioDownloadError("Failed to download audio attachment.") from None

    if not audio_bytes:
        raise AudioDownloadError("Downloaded audio file is empty.")

    mime_type = resolve_audio_mime_type(
        response_ct,
        attachment_ct if isinstance(attachment_ct, str) else None,
        clean_filename or None,
    )
    if not clean_filename:
        ext = _AUDIO_MIME_DEFAULT_EXTENSIONS.get(mime_type, ".ogg")
        clean_filename = f"audio{ext}"

    return audio_bytes, mime_type, clean_filename


def _collect_server_users(
    guild_state: Any, scopes: list[dict] | None
) -> set[str]:
    server_users: set[str] = set()
    if guild_state is not None:
        raw_users = getattr(guild_state, "users", None)
        if isinstance(raw_users, Mapping):
            server_users.update(
                str(u).strip().lower() for u in raw_users.keys() if str(u).strip()
            )
        elif raw_users is not None:
            server_users.update(
                str(u).strip().lower() for u in raw_users if str(u).strip()
            )
        main_ledger = getattr(guild_state, "main_ledger", None)
        if main_ledger is not None:
            server_users.update(
                str(u).strip().lower()
                for u in (getattr(main_ledger, "users", None) or ())
                if str(u).strip()
            )
    if not server_users and scopes:
        for scope in scopes:
            if scope.get("isMain") or scope.get("ledgerId") == "main":
                server_users.update(
                    str(u).strip().lower()
                    for u in (scope.get("users") or ())
                    if str(u).strip()
                )
    return server_users


def _resolve_target_ledger_for_extraction(
    target_group: str | None,
    *,
    guild_state: Any,
    default_ledger: Any,
    scopes: list[dict] | None,
    explicit_locked: bool,
) -> tuple[Any, str | None, str | None]:
    """Return ``(target_ledger, unmatched_group_name, warning_message)``."""
    if explicit_locked:
        return default_ledger, None, None

    raw_target = (target_group or "").strip().lower() or None
    if raw_target is None:
        return default_ledger, None, None

    if raw_target in ("server", "main"):
        main_ledger = (
            getattr(guild_state, "main_ledger", None)
            if guild_state is not None
            else None
        )
        if main_ledger is not None:
            return main_ledger, None, None
        default_is_main = bool(
            getattr(
                default_ledger,
                "is_main",
                getattr(default_ledger, "ledger_id", "main") == "main",
            )
        )
        if default_is_main:
            return default_ledger, None, None
        if scopes:
            main_scope = next(
                (
                    scope
                    for scope in scopes
                    if scope.get("isMain") or scope.get("ledgerId") == "main"
                ),
                None,
            )
            if main_scope is not None:
                return (
                    SimpleNamespace(
                        ledger_id=str(main_scope.get("ledgerId") or "main"),
                        name=str(main_scope.get("name") or "server"),
                        is_main=True,
                        base_currency=str(
                            main_scope.get("baseCurrency") or UNIFIED_CURRENCY
                        ).upper(),
                        users=list(main_scope.get("users") or []),
                    ),
                    None,
                    None,
                )
        return default_ledger, None, None

    matched_ledger: Any = None
    if scopes is not None:
        matched_scope = next(
            (
                scope
                for scope in scopes
                if not (scope.get("isMain") or scope.get("ledgerId") == "main")
                and str(scope.get("name") or "").strip().lower() == raw_target
            ),
            None,
        )
        if matched_scope is not None:
            lid = str(matched_scope.get("ledgerId") or "")
            if guild_state is not None and lid:
                matched_ledger = guild_state.get_ledger(lid)
            elif lid and getattr(default_ledger, "ledger_id", None) == lid:
                matched_ledger = default_ledger
            elif lid:
                matched_ledger = SimpleNamespace(
                    ledger_id=lid,
                    name=str(matched_scope.get("name") or lid),
                    is_main=bool(matched_scope.get("isMain", lid == "main")),
                    base_currency=str(
                        matched_scope.get("baseCurrency") or UNIFIED_CURRENCY
                    ).upper(),
                    users=list(matched_scope.get("users") or []),
                )
    else:
        default_is_main = getattr(
            default_ledger,
            "is_main",
            getattr(default_ledger, "ledger_id", "main") == "main",
        )
        default_name = str(getattr(default_ledger, "name", "") or "").strip().lower()
        if not default_is_main and default_name == raw_target:
            matched_ledger = default_ledger

    if matched_ledger is not None:
        return matched_ledger, None, None

    default_name_display = str(getattr(default_ledger, "name", "server") or "server")
    warning = (
        f"Group '{raw_target}' wasn't matched to your groups — "
        f"defaulted to {default_name_display}."
    )
    return default_ledger, raw_target, warning


def sanitize_parse_extraction(
    extraction: PaymentParseExtraction,
    *,
    guild_state: Any,
    default_ledger: Any,
    scopes: list[dict] | None,
    explicit_locked: bool,
) -> SanitizedBatch:
    """Validate and sanitize an LLM extraction against live ledger membership and currency rules."""
    target_ledger, unmatched_group_name, group_warning = (
        _resolve_target_ledger_for_extraction(
            extraction.target_group,
            guild_state=guild_state,
            default_ledger=default_ledger,
            scopes=scopes,
            explicit_locked=explicit_locked,
        )
    )

    target_ledger_id = str(getattr(target_ledger, "ledger_id", "main") or "main")
    target_ledger_name = str(getattr(target_ledger, "name", "server") or "server")
    target_is_main = bool(
        getattr(target_ledger, "is_main", target_ledger_id == "main")
    )
    raw_base_cur = str(
        getattr(target_ledger, "base_currency", UNIFIED_CURRENCY) or UNIFIED_CURRENCY
    ).strip().upper()
    target_base_currency = (
        raw_base_cur if raw_base_cur in SUPPORTED_CURRENCY else UNIFIED_CURRENCY
    )

    raw_ledger_users = list(getattr(target_ledger, "users", None) or [])
    canonical_users: dict[str, str] = {}
    for uname in raw_ledger_users:
        if isinstance(uname, str) and uname.strip():
            canonical_users[uname.strip().lower()] = uname.strip()

    server_users = _collect_server_users(guild_state, scopes)

    batch_warnings: list[str] = []
    if group_warning is not None:
        batch_warnings.append(group_warning)

    sanitized_entries: list[SanitizedEntry] = []
    for raw_entry in extraction.payments or []:
        entry_warnings: list[str] = []
        unknown_names: list[str] = []
        non_group_members: list[str] = []

        def _record_dropped(raw_name: str) -> None:
            if not target_is_main and raw_name in server_users:
                if raw_name not in non_group_members:
                    non_group_members.append(raw_name)
            else:
                if raw_name not in unknown_names:
                    unknown_names.append(raw_name)

        # Filter payers against target_ledger.users while preserving order & deduplicating
        payers: list[str] = []
        seen_payers: set[str] = set()
        for raw_payer in raw_entry.ppl_to_pay or []:
            if not isinstance(raw_payer, str):
                continue
            cleaned = raw_payer.strip().lower()
            if not cleaned:
                continue
            canonical = canonical_users.get(cleaned)
            if canonical is not None:
                if canonical not in seen_payers:
                    seen_payers.add(canonical)
                    payers.append(canonical)
            else:
                _record_dropped(cleaned)

        # Filter payee against target_ledger.users
        payee: str | None = None
        if isinstance(raw_entry.ppl_get_paid, str) and raw_entry.ppl_get_paid.strip():
            cleaned_payee = raw_entry.ppl_get_paid.strip().lower()
            canonical_payee = canonical_users.get(cleaned_payee)
            if canonical_payee is not None:
                payee = canonical_payee
            else:
                _record_dropped(cleaned_payee)

        if non_group_members:
            if len(non_group_members) == 1:
                entry_warnings.append(
                    f"User '{non_group_members[0]}' is not a member of group "
                    f"'{target_ledger_name}' (ignored)."
                )
            else:
                joined = ", ".join(f"'{n}'" for n in non_group_members)
                entry_warnings.append(
                    f"Users {joined} are not members of group "
                    f"'{target_ledger_name}' (ignored)."
                )
        if unknown_names:
            if len(unknown_names) == 1:
                entry_warnings.append(f"Unknown user '{unknown_names[0]}' was ignored.")
            else:
                joined = ", ".join(f"'{n}'" for n in unknown_names)
                entry_warnings.append(f"Unknown users {joined} were ignored.")

        # Self-owe stripping: multi-payer split drops payee; single self-owe clears payers
        if payee is not None and payee in payers:
            if len(payers) > 1:
                payers = [p for p in payers if p != payee]
            else:
                payers = []
                entry_warnings.append(
                    f"'{payee}' cannot owe/pay back themselves — please pick the other person."
                )

        operation_owe = (raw_entry.operation or "owe").strip().lower() != "payback"

        # Currency validation against SUPPORTED_CURRENCY
        raw_cur = (raw_entry.currency or "").strip().upper()
        if raw_cur and raw_cur in SUPPORTED_CURRENCY:
            currency = raw_cur
        else:
            if raw_cur:
                entry_warnings.append(
                    f"Unsupported currency '{raw_cur}' defaulted to {target_base_currency}."
                )
            currency = target_base_currency

        # Amount rounding & positivity check
        amount: float | None = None
        if raw_entry.amount is not None and not isinstance(raw_entry.amount, bool):
            try:
                num = float(raw_entry.amount)
            except (TypeError, ValueError):
                num = math.nan
            if math.isfinite(num) and num > 0:
                rounded = round(num, ROUND_OFF_DP)
                if rounded > 0:
                    amount = rounded

        # Reason normalization (collapse whitespace, cap at 120 chars)
        reason = re.sub(r"\s+", " ", (raw_entry.reason or "")).strip()[
            :_MAX_REASON_CHARS
        ]

        missing_fields: list[str] = []
        if not payers:
            missing_fields.append("payer")
        if payee is None:
            missing_fields.append("payee")
        if amount is None:
            missing_fields.append("amount")

        sanitized_entries.append(
            SanitizedEntry(
                ppl_to_pay=payers,
                operation_owe=operation_owe,
                ppl_get_paid=payee,
                amount=amount,
                service_charge=bool(raw_entry.service_charge),
                currency=currency,
                reason=reason,
                ledger_id=target_ledger_id,
                warnings=entry_warnings,
                missing_fields=missing_fields,
            )
        )
        for warning in entry_warnings:
            if warning not in batch_warnings:
                batch_warnings.append(warning)

    transcript = re.sub(r"\s+", " ", (extraction.transcript or "")).strip()
    llm_notes = re.sub(r"\s+", " ", (extraction.notes or "")).strip()

    return SanitizedBatch(
        target_ledger=target_ledger,
        entries=sanitized_entries,
        unmatched_group_name=unmatched_group_name,
        warnings=batch_warnings,
        transcript=transcript,
        llm_notes=llm_notes,
    )


def _format_heard_line(
    transcript: str, *, max_chars: int = _MAX_HEARD_DISPLAY_CHARS
) -> str | None:
    cleaned = re.sub(r"\s+", " ", (transcript or "")).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 3].rstrip() + "..."
    return f'🎙️ Heard: "{cleaned}"'


def _compute_command_text_override(
    ctx: Any,
    *,
    trigger_kind: Literal["mention", "voice", "pm_audio"],
    has_audio: bool,
    transcript: str,
) -> str:
    clean_transcript = re.sub(r"\s+", " ", (transcript or "")).strip()
    if trigger_kind == "mention":
        if not has_audio:
            return str(getattr(getattr(ctx, "message", None), "content", "") or "")
        return f"@bot (audio) {clean_transcript}".strip()[:_MAX_COMMAND_OVERRIDE_CHARS]
    if trigger_kind == "pm_audio":
        return f"!pm (audio) {clean_transcript}".strip()[:_MAX_COMMAND_OVERRIDE_CHARS]
    return f"[voice] {clean_transcript}".strip()[:_MAX_COMMAND_OVERRIDE_CHARS]


def _format_user_error(exc: Exception) -> str:
    if isinstance(exc, AudioDownloadError):
        safe = re.sub(r"\s+", " ", _sanitize_secret_text(str(exc))).strip()
        return (safe or "Failed to download audio attachment.")[:300]
    if isinstance(exc, LLMConfigError):
        safe = re.sub(r"\s+", " ", _sanitize_secret_text(str(exc))).strip()
        return (safe or "AI payment parser is not configured properly.")[:300]
    if isinstance(exc, TimeoutError):
        return "Timed out while parsing payment. Please try again."
    if isinstance(exc, LLMError):
        safe = _sanitize_secret_text(str(exc)).lower()
        if "timed out" in safe:
            return "Timed out while parsing payment. Please try again."
        return "Failed to parse payment with AI. Please try again or use !pm directly."
    return "Failed to parse payment with AI. Please try again or use !pm directly."


def _build_source_note(
    *,
    transcript: str = "",
    has_audio: bool = False,
    warnings: list[str] | None = None,
    llm_notes: str = "",
) -> str | None:
    cleaned_warnings: list[str] = []
    for warning in warnings or []:
        cleaned = re.sub(r"\s+", " ", warning).strip()
        if not cleaned:
            continue
        formatted = cleaned if cleaned.startswith("⚠️") else f"⚠️ {cleaned}"
        if formatted not in cleaned_warnings:
            cleaned_warnings.append(formatted)

    clean_notes = re.sub(r"\s+", " ", (llm_notes or "")).strip()
    note_line = ""
    if clean_notes:
        note_line = (
            clean_notes if clean_notes.startswith("⚠️") else f"⚠️ Note: {clean_notes}"
        )

    has_extra_notes = bool(cleaned_warnings or note_line)
    heard_budget = 140 if has_extra_notes else _MAX_HEARD_DISPLAY_CHARS
    heard_line = (
        _format_heard_line(transcript, max_chars=heard_budget) if has_audio else None
    )

    lines: list[str] = []
    if heard_line:
        lines.append(heard_line)
    lines.extend(cleaned_warnings)
    if note_line and note_line not in lines:
        lines.append(note_line)
    return "\n".join(lines) if lines else None


class LLMSource:
    """Acquire PaymentDraft(s) by parsing natural-language text and/or audio via LLM."""

    def __init__(
        self,
        default_ledger: Any,
        *,
        guild_state: Any = None,
        scopes: list[dict] | None = None,
        explicit_locked: bool = False,
        input_view_cls: type = InputView,
        confirm_batch_view_cls: type = ConfirmBatchView,
        parser: Callable[..., Awaitable[PaymentParseResult]] = parse_payment_input,
        http_client_factory: Any = httpx.AsyncClient,
        timeout_seconds: float | None = None,
    ) -> None:
        self.default_ledger = default_ledger
        self.guild_state = guild_state
        self.scopes = list(scopes) if scopes is not None else None
        self.explicit_locked = bool(explicit_locked)
        self.input_view_cls = input_view_cls
        self.confirm_batch_view_cls = confirm_batch_view_cls
        self.parser = parser
        self.http_client_factory = http_client_factory
        self.timeout_seconds = timeout_seconds

    def _resolve_timeout(self) -> float:
        if self.timeout_seconds is None:
            return float(LLM_TIMEOUT_SECONDS)
        value = float(self.timeout_seconds)
        if not math.isfinite(value) or value <= 0:
            return float(LLM_TIMEOUT_SECONDS)
        return value

    def _resolve_scopes(self, author_id: Any) -> list[dict] | None:
        if self.scopes is not None:
            return list(self.scopes)
        if self.guild_state is not None and hasattr(
            self.guild_state, "build_scopes_for_discord_user"
        ):
            return list(self.guild_state.build_scopes_for_discord_user(author_id))
        return None

    def _resolve_llm_context(
        self, effective_scopes: list[dict] | None
    ) -> tuple[list[str], list[dict[str, Any]] | None]:
        if self.explicit_locked:
            return sorted(set(self.default_ledger.users)), None

        if (
            effective_scopes
            and len(effective_scopes) > 1
            and self.guild_state is not None
            and getattr(self.guild_state, "main_ledger", None) is not None
        ):
            valid_users = sorted(set(self.guild_state.main_ledger.users))
        elif effective_scopes and len(effective_scopes) > 1:
            combined_users: set[str] = set(self.default_ledger.users)
            for scope in effective_scopes:
                combined_users.update(scope.get("users") or ())
            valid_users = sorted(combined_users)
        else:
            valid_users = sorted(set(self.default_ledger.users))

        available_groups: list[dict[str, Any]] = [
            {
                "name": str(scope.get("name") or scope.get("ledgerId") or ""),
                "base_currency": str(
                    scope.get("baseCurrency") or UNIFIED_CURRENCY
                ).upper(),
                "members": list(scope.get("users") or []),
            }
            for scope in (effective_scopes or [])
            if not (scope.get("isMain") or scope.get("ledgerId") == "main")
        ]
        return valid_users, (available_groups or None)

    async def acquire(
        self,
        ctx: Any,
        *,
        text: str | None = None,
        audio_attachment: Any = None,
        audio_speaker: str | None = None,
        referenced_text: str | None = None,
        referenced_speaker: str | None = None,
        trigger_kind: Literal["mention", "voice", "pm_audio"] = "mention",
    ) -> AcquireResult:
        if not getattr(self.default_ledger, "users", None):
            await ctx.reply(B(_NO_USERS_MSG))
            return AcquireResult(
                drafts=[],
                errors=[],
                allows_edit=False,
                handled=True,
            )

        has_audio = audio_attachment is not None
        status_text = (
            B("🎙️ Listening and parsing payment...")
            if has_audio
            else B("🤖 Parsing payment...")
        )
        status_msg = await ctx.reply(status_text)

        effective_scopes = self._resolve_scopes(ctx.author.id)
        valid_users, available_groups = self._resolve_llm_context(effective_scopes)
        speaker = (
            self.guild_state.get_username_by_discord_id(ctx.author.id)
            if self.guild_state is not None
            and hasattr(self.guild_state, "get_username_by_discord_id")
            else None
        )
        base_currency = str(
            getattr(self.default_ledger, "base_currency", UNIFIED_CURRENCY)
            or UNIFIED_CURRENCY
        ).strip().upper()
        default_ledger_name = str(
            getattr(self.default_ledger, "name", "server") or "server"
        )

        total_timeout = self._resolve_timeout()
        deadline = time.monotonic() + total_timeout

        try:
            audio_bytes: bytes | None = None
            audio_mime_type: str | None = None
            audio_filename: str | None = None
            if audio_attachment is not None:
                audio_bytes, audio_mime_type, audio_filename = (
                    await download_audio_attachment(
                        audio_attachment,
                        timeout_seconds=total_timeout,
                        max_bytes=MAX_AUDIO_BYTES,
                        http_client_factory=self.http_client_factory,
                    )
                )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Payment parsing timed out before LLM request.")

            parser_kwargs: dict[str, Any] = {
                "text": text,
                "audio_bytes": audio_bytes,
                "audio_mime_type": audio_mime_type,
                "audio_filename": audio_filename,
                "audio_speaker": audio_speaker,
                "referenced_text": referenced_text,
                "referenced_speaker": referenced_speaker,
                "valid_users": valid_users,
                "speaker": speaker,
                "base_currency": base_currency,
                "default_ledger_name": default_ledger_name,
                "available_groups": available_groups,
                "timeout_seconds": remaining,
            }
            filtered_parser_kwargs = _filter_supported_kwargs(
                self.parser, parser_kwargs
            )
            parse_result = await asyncio.wait_for(
                self.parser(**filtered_parser_kwargs),
                timeout=remaining,
            )
        except (AudioDownloadError, LLMConfigError, LLMError, TimeoutError) as exc:
            sanitized_log = _sanitize_secret_text(str(exc))
            logger.error(
                "LLM payment acquisition failed (%s): %s",
                type(exc).__name__,
                sanitized_log,
            )
            user_error = _format_user_error(exc)
            await status_msg.edit(content=B(user_error), view=None, embed=None)
            return AcquireResult(
                drafts=[],
                errors=[],
                allows_edit=False,
                handled=True,
            )

        batch = sanitize_parse_extraction(
            parse_result.extraction,
            guild_state=self.guild_state,
            default_ledger=self.default_ledger,
            scopes=effective_scopes,
            explicit_locked=self.explicit_locked,
        )

        command_text_override = _compute_command_text_override(
            ctx,
            trigger_kind=trigger_kind,
            has_audio=has_audio,
            transcript=batch.transcript,
        )
        heard_line = _format_heard_line(batch.transcript) if has_audio else None

        # Branch 0: No payments detected
        if not batch.entries:
            lines: list[str] = []
            if heard_line:
                lines.append(heard_line)
            lines.append(
                B(
                    "Couldn't find a payment in that message. "
                    "Try again or use !pm directly."
                )
            )
            if batch.llm_notes:
                lines.append(f"-# {batch.llm_notes[:200]}")
            await status_msg.edit(
                content="\n".join(lines)[:2000], view=None, embed=None
            )
            return AcquireResult(
                drafts=[],
                errors=[],
                allows_edit=False,
                handled=True,
                command_text_override=command_text_override,
            )

        user_discord_map = (
            dict(self.guild_state.users)
            if self.guild_state is not None
            and isinstance(getattr(self.guild_state, "users", None), Mapping)
            else None
        )

        async def _open_single_ui(
            entry: SanitizedEntry,
            *,
            warnings: list[str],
        ) -> AcquireResult:
            source_note = _build_source_note(
                transcript=batch.transcript,
                has_audio=has_audio,
                warnings=warnings,
                llm_notes=batch.llm_notes,
            )
            ui_source = UISource(
                batch.target_ledger,
                input_view_cls=self.input_view_cls,
                user_discord_map=user_discord_map,
                scopes=effective_scopes,
            )
            ui_result = await ui_source.acquire(
                ctx,
                prev_draft=entry.to_payment_draft(),
                status_message=status_msg,
                source_note=source_note,
            )
            ui_result.command_text_override = command_text_override
            return ui_result

        # Branch 1: Single parsed payment (complete or partial) -> InputView
        if len(batch.entries) == 1:
            return await _open_single_ui(batch.entries[0], warnings=batch.warnings)

        # Branch 2+: Reject unmatched explicit target_group before opening ConfirmBatchView
        if batch.unmatched_group_name is not None:
            lines = []
            if heard_line:
                lines.append(heard_line)
            lines.append(
                B(
                    f"Group '{batch.unmatched_group_name}' was not found "
                    "or you are not a member."
                )
            )
            await status_msg.edit(
                content="\n".join(lines)[:2000], view=None, embed=None
            )
            return AcquireResult(
                drafts=[],
                errors=[],
                allows_edit=False,
                handled=True,
                command_text_override=command_text_override,
            )

        valid_items = [
            (idx, entry)
            for idx, entry in enumerate(batch.entries, start=1)
            if entry.is_complete
        ]
        incomplete_items = [
            (idx, entry)
            for idx, entry in enumerate(batch.entries, start=1)
            if not entry.is_complete
        ]

        # Sub-case 2a: 0 valid entries -> fall back to InputView for first partial entry
        if not valid_items:
            first_partial = next(
                (
                    entry
                    for entry in batch.entries
                    if entry.ppl_to_pay
                    or entry.ppl_get_paid is not None
                    or entry.amount is not None
                    or entry.reason
                ),
                batch.entries[0],
            )
            skipped_count = len(batch.entries) - 1
            noun = "entry" if skipped_count == 1 else "entries"
            verb = "was" if skipped_count == 1 else "were"
            fallback_note = (
                f"{skipped_count} other parsed {noun} could not be completed "
                f"and {verb} skipped."
            )
            return await _open_single_ui(
                first_partial,
                warnings=[fallback_note, *first_partial.warnings],
            )

        # Sub-case 2b: 1 valid + 0 incomplete (defensive) -> single InputView
        if len(valid_items) == 1 and not incomplete_items:
            return await _open_single_ui(
                valid_items[0][1], warnings=valid_items[0][1].warnings
            )

        # Sub-case 2c: 2+ valid, or 1 valid + skipped warnings -> ConfirmBatchView
        valid_drafts = [entry.to_payment_draft() for _, entry in valid_items]
        batch_warnings: list[str] = []
        for display_idx, (_, entry) in enumerate(valid_items, start=1):
            for warning in entry.warnings:
                batch_warnings.append(f"Payment #{display_idx}: {warning}")
        for orig_idx, entry in incomplete_items:
            detail_parts: list[str] = []
            if entry.missing_fields:
                detail_parts.append(f"missing {', '.join(entry.missing_fields)}")
            if entry.warnings:
                detail_parts.append("; ".join(entry.warnings))
            detail = " — ".join(detail_parts) if detail_parts else "incomplete details"
            batch_warnings.append(f"Skipped parsed item #{orig_idx}: {detail}")

        batch_source_note = _build_source_note(
            transcript=batch.transcript,
            has_audio=has_audio,
            warnings=None,
            llm_notes=batch.llm_notes,
        )

        target_ledger_id = str(getattr(batch.target_ledger, "ledger_id", "main") or "main")
        target_ledger_name = str(getattr(batch.target_ledger, "name", "server") or "server")
        target_is_main = bool(
            getattr(batch.target_ledger, "is_main", target_ledger_id == "main")
        )
        raw_base_cur = str(
            getattr(batch.target_ledger, "base_currency", UNIFIED_CURRENCY)
            or UNIFIED_CURRENCY
        ).strip().upper()
        target_base_currency = (
            raw_base_cur if raw_base_cur in SUPPORTED_CURRENCY else UNIFIED_CURRENCY
        )

        view_kwargs = _filter_supported_kwargs(
            self.confirm_batch_view_cls,
            {
                "base_currency": target_base_currency,
                "ledger_name": target_ledger_name,
                "is_main": target_is_main,
                "source_note": batch_source_note,
                "warnings": batch_warnings,
            },
        )
        view = self.confirm_batch_view_cls(ctx.author.id, valid_drafts, **view_kwargs)
        edited = await status_msg.edit(content=None, view=view, embed=view.embed_text)
        view.message = edited if edited is not None else status_msg
        await view.wait()

        if view.cancelled:
            return AcquireResult(
                drafts=[],
                errors=[],
                allows_edit=False,
                cancelled=True,
                command_text_override=command_text_override,
            )
        if not view.confirmed:
            if view.message is not None:
                await view.message.reply(
                    B(f"> Input closed. <@{ctx.author.id}> bro gone where?")
                )
            return AcquireResult(
                drafts=[],
                errors=[],
                allows_edit=False,
                timed_out=True,
                command_text_override=command_text_override,
            )
        return AcquireResult(
            drafts=valid_drafts,
            errors=[],
            allows_edit=False,
            command_text_override=command_text_override,
        )
