import math
from pydantic import BaseModel, field_validator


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
