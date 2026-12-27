const STRICT_DECIMAL_RE = /^[+-]?(?:\d+\.?\d*|\.\d+)$/;

/**
 * Round a finite number to `dp` decimal places, matching server split precision
 * and normalizing -0 to 0.
 */
export function roundAmount(value, dp = 3) {
  const factor = 10 ** dp;
  const adjusted = value + (value >= 0 ? 1e-12 : -1e-12);
  const rounded = Math.round(adjusted * factor) / factor;
  return rounded === 0 ? 0 : rounded;
}

/**
 * Parse a user-entered price string together with the row's +1 / -1 sign toggle.
 * If the raw input begins with `-`, the negative sign is always honored.
 * Returns a finite number or `null` when empty/invalid.
 */
export function parsePriceInput(raw, sign = 1) {
  const effectiveSign = sign < 0 ? -1 : 1;

  if (typeof raw === "number") {
    if (!Number.isFinite(raw)) {
      return null;
    }
    if (raw === 0) {
      return 0;
    }
    return raw < 0 ? raw : raw * effectiveSign;
  }

  if (typeof raw !== "string") {
    return null;
  }

  const trimmed = raw.trim();
  if (!trimmed || !STRICT_DECIMAL_RE.test(trimmed)) {
    return null;
  }

  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) {
    return null;
  }

  if (parsed === 0) {
    return 0;
  }

  if (trimmed.startsWith("-")) {
    return -Math.abs(parsed);
  }

  return Math.abs(parsed) * effectiveSign;
}

/**
 * Mirror `src/split_math.py::compute_split` on the client for instant preview
 * and inline validation before submission.
 */
export function computeClientSplit({
  payer,
  serviceCharge = false,
  items = [],
  validUsers = null,
  roundDp = 3,
} = {}) {
  const itemErrors = new Map();
  const negativeDebtors = [];
  const errors = [];

  const validUserSet = Array.isArray(validUsers) ? new Set(validUsers) : null;

  const hasValidPayer =
    typeof payer === "string" &&
    payer.trim().length > 0 &&
    (!validUserSet || validUserSet.has(payer));

  if (!hasValidPayer) {
    errors.push(
      typeof payer === "string" && payer.trim().length > 0
        ? `Invalid payer: ${payer}.`
        : "Select who paid for this receipt."
    );
  }

  if (!Array.isArray(items) || items.length === 0) {
    errors.push("Add at least one item to split.");
  }

  const subtotals = new Map();

  if (Array.isArray(items)) {
    items.forEach((item, index) => {
      const reasons = [];

      const rawPrice = item?.price;
      const validPrice =
        typeof rawPrice === "number" &&
        Number.isFinite(rawPrice) &&
        rawPrice !== 0;
      if (!validPrice) {
        reasons.push("Enter a non-zero price");
      }

      const rawOwners = item?.owners;
      const uniqueOwners = [];
      const seenOwners = new Set();
      let hasUnknownOwner = false;

      if (Array.isArray(rawOwners)) {
        for (const owner of rawOwners) {
          if (typeof owner !== "string" || !owner) {
            hasUnknownOwner = true;
            continue;
          }
          if (validUserSet && !validUserSet.has(owner)) {
            hasUnknownOwner = true;
            continue;
          }
          if (!seenOwners.has(owner)) {
            seenOwners.add(owner);
            uniqueOwners.push(owner);
          }
        }
      }

      if (hasUnknownOwner) {
        reasons.push("Remove unknown owners");
      } else if (uniqueOwners.length === 0) {
        reasons.push("Select at least one person");
      }

      if (reasons.length > 0) {
        itemErrors.set(index, `${reasons.join(" · ")}.`);
        return;
      }

      const share = rawPrice / uniqueOwners.length;
      for (const owner of uniqueOwners) {
        subtotals.set(owner, (subtotals.get(owner) ?? 0) + share);
      }
    });
  }

  if (hasValidPayer) {
    subtotals.delete(payer);
  }

  const sortedDebtors = Array.from(subtotals.keys()).sort((a, b) =>
    a < b ? -1 : a > b ? 1 : 0
  );

  const multiplier = serviceCharge ? 1.1 : 1.0;
  const debtors = [];

  for (const debtor of sortedDebtors) {
    let subtotal = subtotals.get(debtor) ?? 0;
    if (Math.abs(subtotal) <= 1e-9) {
      subtotal = 0;
    }

    if (subtotal < 0) {
      const negAmount = roundAmount(subtotal, roundDp);
      negativeDebtors.push({ debtor, amount: negAmount });
      errors.push(
        `${debtor} has a negative net total (${negAmount.toFixed(2)}). Adjust discounts or owners.`
      );
      continue;
    }

    const finalAmount = roundAmount(subtotal * multiplier, roundDp);
    if (finalAmount > 0) {
      debtors.push({ debtor, amount: finalAmount });
    }
  }

  const totalOwed = roundAmount(
    debtors.reduce((sum, entry) => sum + entry.amount, 0),
    roundDp
  );

  if (itemErrors.size > 0) {
    errors.push(
      itemErrors.size === 1
        ? "1 item needs a valid price and owner."
        : `${itemErrors.size} items need a valid price and owner.`
    );
  }

  if (
    hasValidPayer &&
    Array.isArray(items) &&
    items.length > 0 &&
    itemErrors.size === 0 &&
    negativeDebtors.length === 0 &&
    debtors.length === 0
  ) {
    errors.push("At least one person other than the payer must owe more than 0.");
  }

  const ok =
    errors.length === 0 &&
    itemErrors.size === 0 &&
    negativeDebtors.length === 0 &&
    debtors.length > 0;

  return {
    ok,
    debtors,
    totalOwed,
    itemErrors,
    negativeDebtors,
    errors,
  };
}

/**
 * Apply a scope (ledger/group) switch: update active ledgerId, users, and
 * unifiedCurrency; keep currentPayer if still a member (otherwise fall back to
 * scope.defaultPayer if valid, or ""); and prune non-members from every item's
 * owners array without mutating input items.
 */
export function applyScopeChange({
  scope,
  currentPayer = "",
  items = [],
} = {}) {
  const safeScope = scope && typeof scope === "object" ? scope : {};
  const ledgerId =
    typeof safeScope.ledgerId === "string" && safeScope.ledgerId.trim()
      ? safeScope.ledgerId.trim()
      : "main";
  const users = Array.isArray(safeScope.users) ? [...safeScope.users] : [];
  const userSet = new Set(users);
  const rawCurrency =
    typeof safeScope.baseCurrency === "string"
      ? safeScope.baseCurrency.trim().toUpperCase()
      : "";
  const unifiedCurrency = rawCurrency || "HKD";

  let payer = "";
  if (typeof currentPayer === "string" && userSet.has(currentPayer)) {
    payer = currentPayer;
  } else if (
    typeof safeScope.defaultPayer === "string" &&
    userSet.has(safeScope.defaultPayer)
  ) {
    payer = safeScope.defaultPayer;
  }

  const nextItems = Array.isArray(items)
    ? items.map((item) => {
        const owners = Array.isArray(item?.owners)
          ? item.owners.filter((owner) => userSet.has(owner))
          : [];
        return {
          ...item,
          owners,
        };
      })
    : [];

  return {
    ledgerId,
    users,
    unifiedCurrency,
    payer,
    items: nextItems,
  };
}

