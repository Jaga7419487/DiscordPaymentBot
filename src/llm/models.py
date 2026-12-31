import math
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class LLMError(Exception):
    """Base exception for receipt extraction LLM failures."""


class LLMConfigError(LLMError):
    """Raised when LLM provider configuration or credentials are invalid or missing."""


class ExtractedItem(BaseModel):
    id: str = ""
    name: str
    price: float

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Item name must not be empty")
        return cleaned

    @field_validator("price")
    @classmethod
    def validate_price(cls, value: float) -> float:
        if not math.isfinite(value) or value == 0:
            raise ValueError("Item price must be a finite non-zero number")
        return value


class ReceiptExtraction(BaseModel):
    title: str = ""
    currency: str = "HKD"
    service_charge_detected: bool = False
    items: list[ExtractedItem]

    @field_validator("title", mode="before")
    @classmethod
    def normalize_title(cls, value: object) -> object:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_currency(cls, value: object) -> object:
        if value is None:
            return "HKD"
        if isinstance(value, str):
            return value.strip().upper() or "HKD"
        return value

    @field_validator("service_charge_detected", mode="before")
    @classmethod
    def normalize_service_charge_detected(cls, value: object) -> object:
        if value is None:
            return False
        return value


class ExtractionResult(BaseModel):
    extraction: ReceiptExtraction
    provider: str
    model: str
    reasoning_effort: str | None = None
    latency_ms: int


class ParsedPaymentEntry(BaseModel):
    ppl_to_pay: list[str] = Field(default_factory=list)
    operation: Literal["owe", "payback"] = "owe"
    ppl_get_paid: str | None = None
    amount: float | None = None
    service_charge: bool = False
    currency: str | None = None
    reason: str = ""

    @field_validator("ppl_to_pay", mode="before")
    @classmethod
    def normalize_ppl_to_pay(cls, value: object) -> object:
        if value is None:
            return []
        if isinstance(value, str):
            raw_items: list[object] = value.split(",")
        elif isinstance(value, (list, tuple)):
            raw_items = list(value)
        else:
            return value

        normalized: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            if item is None:
                continue
            if not isinstance(item, str):
                return value
            cleaned = item.strip().lower()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                normalized.append(cleaned)
        return normalized

    @field_validator("operation", mode="before")
    @classmethod
    def normalize_operation(cls, value: object) -> object:
        if value is None:
            return "owe"
        if isinstance(value, str):
            cleaned = " ".join(value.strip().lower().split())
            if cleaned in {"pay", "paid", "pay back", "payback", "pay_back", "pay-back"}:
                return "payback"
            if cleaned in {"", "owe", "owes"}:
                return "owe"
            return cleaned
        return value

    @field_validator("ppl_get_paid", mode="before")
    @classmethod
    def normalize_ppl_get_paid(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            return value.strip().lower() or None
        return value

    @field_validator("amount", mode="before")
    @classmethod
    def normalize_amount(cls, value: object) -> object:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            num = float(value)
            return num if math.isfinite(num) and num > 0 else None
        if isinstance(value, str):
            cleaned = value.strip()
            if not cleaned:
                return None
            try:
                num = float(cleaned)
            except ValueError:
                return value
            return num if math.isfinite(num) and num > 0 else None
        return value

    @field_validator("service_charge", mode="before")
    @classmethod
    def normalize_service_charge(cls, value: object) -> object:
        if value is None:
            return False
        if isinstance(value, str) and not value.strip():
            return False
        return value

    @field_validator("currency", mode="before")
    @classmethod
    def normalize_currency(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            return value.strip().upper() or None
        return value

    @field_validator("reason", mode="before")
    @classmethod
    def normalize_reason(cls, value: object) -> object:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value


class PaymentParseExtraction(BaseModel):
    transcript: str = ""
    target_group: str | None = None
    payments: list[ParsedPaymentEntry] = Field(default_factory=list)
    notes: str = ""

    @field_validator("transcript", "notes", mode="before")
    @classmethod
    def normalize_text_field(cls, value: object) -> object:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("target_group", mode="before")
    @classmethod
    def normalize_target_group(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            return value.strip().lower() or None
        return value

    @field_validator("payments", mode="before")
    @classmethod
    def normalize_payments(cls, value: object) -> object:
        if value is None:
            return []
        return value


class PaymentParseResult(BaseModel):
    extraction: PaymentParseExtraction
    provider: str
    model: str
    reasoning_effort: str | None = None
    latency_ms: int
