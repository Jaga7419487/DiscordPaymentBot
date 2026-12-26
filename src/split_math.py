from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math


class SplitValidationError(ValueError):
    """Raised when a receipt split request fails server-side validation."""


@dataclass(frozen=True)
class DebtorShare:
    debtor: str
    amount: float


@dataclass(frozen=True)
class SplitResult:
    payer: str
    currency: str
    service_charge: bool
    exchange_rate: float
    records: list[DebtorShare]


def compute_split(
    payer: str,
    currency: str,
    service_charge: bool,
    items: list[dict],
    valid_users: list[str],
    supported_currencies: dict[str, str],
    unified_currency: str = "HKD",
    exchange_rate: float = 1.0,
    round_dp: int = 3,
) -> SplitResult:
    """Compute server-authoritative per-debtor shares for a receipt split.

    Validates payer, currency, exchange rate, and line items; splits each item
    equally across its deduplicated owners; excludes the payer; rejects any
    non-payer debtor whose net subtotal is negative; applies the optional 10%
    service charge and currency conversion; rounds to ``round_dp`` decimal
    places; omits zero-net debtors; and returns debtors sorted alphabetically.
    """
    valid_user_set = set(valid_users)
    if not isinstance(payer, str) or payer not in valid_user_set:
        raise SplitValidationError(f"Invalid payer: {payer!r}.")

    if not isinstance(currency, str):
        raise SplitValidationError("Currency must be a valid currency code.")
    normalized_currency = currency.strip().upper()
    if normalized_currency not in supported_currencies:
        raise SplitValidationError(f"Unsupported currency: {currency!r}.")

    if isinstance(exchange_rate, bool) or not isinstance(exchange_rate, (int, float)):
        raise SplitValidationError("Exchange rate must be a finite positive number.")
    rate = float(exchange_rate)
    if not math.isfinite(rate) or rate <= 0:
        raise SplitValidationError("Exchange rate must be a finite positive number.")

    normalized_unified = unified_currency.strip().upper() if isinstance(unified_currency, str) else "HKD"
    if normalized_currency == normalized_unified:
        rate = 1.0

    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)) or len(items) == 0:
        raise SplitValidationError("At least one item is required.")

    subtotals: dict[str, float] = {}
    for index, item in enumerate(items, start=1):
        if not isinstance(item, Mapping):
            raise SplitValidationError(f"Item #{index} must be an object.")

        raw_price = item.get("price")
        if isinstance(raw_price, bool) or not isinstance(raw_price, (int, float)):
            raise SplitValidationError(f"Item #{index} has an invalid price.")
        price = float(raw_price)
        if not math.isfinite(price) or price == 0.0:
            raise SplitValidationError(f"Item #{index} must have a finite non-zero price.")

        raw_owners = item.get("owners")
        if (
            not isinstance(raw_owners, Sequence)
            or isinstance(raw_owners, (str, bytes))
            or len(raw_owners) == 0
        ):
            raise SplitValidationError(f"Item #{index} must have at least one owner.")

        unique_owners: list[str] = []
        seen_owners: set[str] = set()
        for owner in raw_owners:
            if not isinstance(owner, str) or owner not in valid_user_set:
                raise SplitValidationError(f"Item #{index} has unknown owner: {owner!r}.")
            if owner not in seen_owners:
                seen_owners.add(owner)
                unique_owners.append(owner)

        share = price / len(unique_owners)
        for owner in unique_owners:
            subtotals[owner] = subtotals.get(owner, 0.0) + share

    # Exclude payer (cannot owe themselves).
    subtotals.pop(payer, None)

    multiplier = (1.1 if service_charge else 1.0) * rate
    records: list[DebtorShare] = []

    for debtor in sorted(subtotals):
        subtotal = subtotals[debtor]
        if math.isclose(subtotal, 0.0, abs_tol=1e-9):
            subtotal = 0.0
        if subtotal < 0.0:
            raise SplitValidationError(
                f"Debtor '{debtor}' has a negative net subtotal ({subtotal:.2f})."
            )
        final_amount = round(subtotal * multiplier, round_dp)
        if final_amount > 0.0:
            records.append(DebtorShare(debtor=debtor, amount=final_amount))

    if not records:
        raise SplitValidationError(
            "At least one non-payer debtor must owe more than 0."
        )

    return SplitResult(
        payer=payer,
        currency=normalized_currency,
        service_charge=bool(service_charge),
        exchange_rate=rate,
        records=records,
    )
