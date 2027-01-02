from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import re

MAX_EXPR_LEN = 100
MAX_EXPR_DEPTH = 16
MAX_EXPR_TOKENS = 64
_DIV_ZERO_EPS = 1e-12
_ASCII_WHITESPACE = " \t\n\r\f\v"
_NUMBER_RE = re.compile(r"^(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$")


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


@dataclass(frozen=True)
class PaybackResult:
    payers: list[str]
    payee: str
    currency: str
    service_charge: bool
    exchange_rate: float
    amount: float


def _tokenize_expression(text: str) -> list[tuple[str, float | str]]:
    normalized = text.replace("（", "(").replace("）", ")")
    tokens: list[tuple[str, float | str]] = []
    i = 0
    length = len(normalized)

    while i < length:
        ch = normalized[i]
        if ch in _ASCII_WHITESPACE:
            i += 1
            continue
        if ch in "+-*/()":
            tokens.append((ch, ch))
            i += 1
        elif ("0" <= ch <= "9") or ch == ".":
            start = i
            while i < length and (("0" <= normalized[i] <= "9") or normalized[i] == "."):
                i += 1
            num_str = normalized[start:i]
            if not _NUMBER_RE.match(num_str):
                raise SplitValidationError(f"Invalid number literal in expression: {num_str!r}.")
            val = float(num_str)
            if not math.isfinite(val):
                raise SplitValidationError("Number literal is not finite.")
            tokens.append(("NUM", val))
        else:
            raise SplitValidationError(f"Unsupported character in expression: {ch!r}.")

        if len(tokens) > MAX_EXPR_TOKENS:
            raise SplitValidationError(
                f"Expression exceeds maximum token limit of {MAX_EXPR_TOKENS}."
            )

    if not tokens:
        raise SplitValidationError("Amount expression cannot be empty.")

    return tokens


def evaluate_amount_expression(raw: str | int | float) -> float:
    """Safely evaluate an arithmetic amount expression without eval().

    Supports +, -, *, /, parentheses () and full-width （）, ASCII decimals,
    and unary +/- with strict bounds on length, token count, and nesting depth.
    """
    if isinstance(raw, bool):
        raise SplitValidationError("Amount must be a finite number or arithmetic expression.")

    if isinstance(raw, (int, float)):
        try:
            val = float(raw)
        except OverflowError as exc:
            raise SplitValidationError("Amount must be a finite number.") from exc
        if not math.isfinite(val):
            raise SplitValidationError("Amount must be a finite number.")
        return 0.0 if val == 0.0 else val

    if not isinstance(raw, str):
        raise SplitValidationError("Amount must be a finite number or arithmetic expression.")

    if len(raw) > MAX_EXPR_LEN:
        raise SplitValidationError(
            f"Expression exceeds maximum length of {MAX_EXPR_LEN} characters."
        )

    tokens = _tokenize_expression(raw)
    pos = 0
    depth = 0
    total_tokens = len(tokens)

    def parse_expr() -> float:
        nonlocal pos
        acc = parse_term()
        while pos < total_tokens and tokens[pos][0] in ("+", "-"):
            op = tokens[pos][0]
            pos += 1
            rhs = parse_term()
            acc = acc + rhs if op == "+" else acc - rhs
            if not math.isfinite(acc):
                raise SplitValidationError("Expression result is not finite.")
        return acc

    def parse_term() -> float:
        nonlocal pos
        acc = parse_unary()
        while pos < total_tokens and tokens[pos][0] in ("*", "/"):
            op = tokens[pos][0]
            pos += 1
            rhs = parse_unary()
            if op == "/":
                if abs(rhs) < _DIV_ZERO_EPS:
                    raise SplitValidationError("Division by zero is not allowed.")
                acc = acc / rhs
            else:
                acc = acc * rhs
            if not math.isfinite(acc):
                raise SplitValidationError("Expression result is not finite.")
        return acc

    def parse_unary() -> float:
        nonlocal pos
        sign = 1.0
        while pos < total_tokens and tokens[pos][0] in ("+", "-"):
            if tokens[pos][0] == "-":
                sign = -sign
            pos += 1
        val = sign * parse_primary()
        if not math.isfinite(val):
            raise SplitValidationError("Expression result is not finite.")
        return val

    def parse_primary() -> float:
        nonlocal pos, depth
        if pos >= total_tokens:
            raise SplitValidationError("Unexpected end of expression.")
        tok_type, tok_val = tokens[pos]
        if tok_type == "NUM":
            pos += 1
            return float(tok_val)
        if tok_type == "(":
            depth += 1
            if depth > MAX_EXPR_DEPTH:
                raise SplitValidationError(
                    f"Expression exceeds maximum nesting depth of {MAX_EXPR_DEPTH}."
                )
            pos += 1
            val = parse_expr()
            if pos >= total_tokens or tokens[pos][0] != ")":
                raise SplitValidationError("Unmatched '(' in expression.")
            pos += 1
            depth -= 1
            return val
        raise SplitValidationError(f"Unexpected token in expression: {tok_val!r}.")

    result = parse_expr()
    if pos != total_tokens:
        raise SplitValidationError(
            f"Unexpected trailing token in expression: {tokens[pos][1]!r}."
        )
    if not math.isfinite(result):
        raise SplitValidationError("Expression result is not finite.")
    return 0.0 if result == 0.0 else result


def normalize_split_items(items: Sequence[Mapping]) -> list[dict]:
    """Evaluate string expression prices on receipt split items without mutating inputs."""
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise SplitValidationError("Items must be a list.")

    normalized_items: list[dict] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, Mapping):
            raise SplitValidationError(f"Item #{index} must be an object.")

        normalized = dict(item)
        raw_price = item.get("price")
        if isinstance(raw_price, str):
            try:
                normalized["price"] = evaluate_amount_expression(raw_price)
            except SplitValidationError as exc:
                raise SplitValidationError(f"Item #{index} has an invalid price: {exc}") from exc
        elif isinstance(raw_price, bool) or not isinstance(raw_price, (int, float)):
            raise SplitValidationError(f"Item #{index} has an invalid price.")
        else:
            try:
                numeric_price = float(raw_price)
            except OverflowError as exc:
                raise SplitValidationError(
                    f"Item #{index} must have a finite non-zero price."
                ) from exc
            if not math.isfinite(numeric_price):
                raise SplitValidationError(f"Item #{index} must have a finite non-zero price.")

        normalized_items.append(normalized)

    return normalized_items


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


@dataclass(frozen=True)
class DirectPaymentResult:
    operation: str
    payers: list[str]
    payee: str
    currency: str
    service_charge: bool
    exchange_rate: float
    amount: float


def compute_direct_payment(
    payers: Sequence[str],
    payee: str,
    amount: str | int | float,
    currency: str,
    service_charge: bool,
    valid_users: Sequence[str],
    supported_currencies: Mapping[str, str],
    *,
    operation: str = "owe",
    unified_currency: str = "HKD",
    exchange_rate: float = 1.0,
    round_dp: int = 3,
) -> DirectPaymentResult:
    """Compute server-authoritative direct `!pm`-style payment (`owe` or `payback`).

    Each selected payer owes or pays back the full converted amount to ``payee``,
    matching Discord `!pm` semantics.
    """
    if operation not in ("owe", "payback"):
        raise SplitValidationError(f"Unsupported payment operation: {operation!r}.")

    valid_user_set = set(valid_users)
    if not isinstance(payee, str) or payee not in valid_user_set:
        raise SplitValidationError(f"Invalid payee: {payee!r}.")

    if (
        not isinstance(payers, Sequence)
        or isinstance(payers, (str, bytes))
        or len(payers) == 0
    ):
        raise SplitValidationError("At least one payer is required.")

    unique_payers: list[str] = []
    seen_payers: set[str] = set()
    self_verb = "owe" if operation == "owe" else "pay back"
    for payer in payers:
        if not isinstance(payer, str) or payer not in valid_user_set:
            raise SplitValidationError(f"Invalid payer: {payer!r}.")
        if payer == payee:
            raise SplitValidationError(f"Payer '{payer}' cannot {self_verb} themselves.")
        if payer not in seen_payers:
            seen_payers.add(payer)
            unique_payers.append(payer)

    if not isinstance(currency, str):
        raise SplitValidationError("Currency must be a valid currency code.")
    normalized_currency = currency.strip().upper()
    if normalized_currency not in supported_currencies:
        raise SplitValidationError(f"Unsupported currency: {currency!r}.")

    if isinstance(exchange_rate, bool) or not isinstance(exchange_rate, (int, float)):
        raise SplitValidationError("Exchange rate must be a finite positive number.")
    try:
        rate = float(exchange_rate)
    except OverflowError as exc:
        raise SplitValidationError("Exchange rate must be a finite positive number.") from exc
    if not math.isfinite(rate) or rate <= 0:
        raise SplitValidationError("Exchange rate must be a finite positive number.")

    normalized_unified = (
        unified_currency.strip().upper() if isinstance(unified_currency, str) else "HKD"
    )
    if normalized_currency == normalized_unified:
        rate = 1.0

    parsed_amount = evaluate_amount_expression(amount)
    amount_label = "Amount" if operation == "owe" else "Payback amount"
    if parsed_amount <= 0.0:
        raise SplitValidationError(f"{amount_label} must be greater than 0.")

    multiplier = (1.1 if service_charge else 1.0) * rate
    final_amount = round(parsed_amount * multiplier, round_dp)
    if not math.isfinite(final_amount) or final_amount <= 0.0:
        raise SplitValidationError(
            f"{amount_label} must be greater than 0 after conversion."
        )

    return DirectPaymentResult(
        operation=operation,
        payers=unique_payers,
        payee=payee,
        currency=normalized_currency,
        service_charge=bool(service_charge),
        exchange_rate=rate,
        amount=final_amount,
    )


def compute_payback(
    payers: Sequence[str],
    payee: str,
    amount: str | int | float,
    currency: str,
    service_charge: bool,
    valid_users: Sequence[str],
    supported_currencies: Mapping[str, str],
    unified_currency: str = "HKD",
    exchange_rate: float = 1.0,
    round_dp: int = 3,
) -> PaybackResult:
    """Compute server-authoritative payback details for one or more payers paying a payee."""
    res = compute_direct_payment(
        payers=payers,
        payee=payee,
        amount=amount,
        currency=currency,
        service_charge=service_charge,
        valid_users=valid_users,
        supported_currencies=supported_currencies,
        operation="payback",
        unified_currency=unified_currency,
        exchange_rate=exchange_rate,
        round_dp=round_dp,
    )
    return PaybackResult(
        payers=res.payers,
        payee=res.payee,
        currency=res.currency,
        service_charge=res.service_charge,
        exchange_rate=res.exchange_rate,
        amount=res.amount,
    )


