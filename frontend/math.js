export const MAX_EXPR_LEN = 100;
export const MAX_EXPR_DEPTH = 16;
export const MAX_EXPR_TOKENS = 64;
export const MAX_BATCH_ENTRIES = 15;

const DIV_ZERO_EPS = 1e-12;
const NUMBER_TOKEN_RE = /^(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)$/;
const ASCII_WHITESPACE = new Set([" ", "\t", "\n", "\r", "\f", "\v"]);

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
 * Safely evaluate an arithmetic amount expression without eval() or Function().
 * Mirrors `src/split_math.py::evaluate_amount_expression` grammar and limits.
 * Returns a finite number (normalizing -0 to 0), or `null` when empty/invalid.
 */
export function evaluateAmountExpression(raw) {
  if (typeof raw === "number") {
    if (!Number.isFinite(raw)) {
      return null;
    }
    return raw === 0 ? 0 : raw;
  }

  if (typeof raw !== "string" || raw.length > MAX_EXPR_LEN) {
    return null;
  }

  const normalized = raw.replaceAll("（", "(").replaceAll("）", ")");
  const tokens = [];
  let i = 0;

  while (i < normalized.length) {
    const ch = normalized[i];
    if (ASCII_WHITESPACE.has(ch)) {
      i += 1;
      continue;
    }
    if (
      ch === "+" ||
      ch === "-" ||
      ch === "*" ||
      ch === "/" ||
      ch === "(" ||
      ch === ")"
    ) {
      tokens.push({ type: ch, value: ch });
      i += 1;
    } else if ((ch >= "0" && ch <= "9") || ch === ".") {
      const start = i;
      while (
        i < normalized.length &&
        ((normalized[i] >= "0" && normalized[i] <= "9") || normalized[i] === ".")
      ) {
        i += 1;
      }
      const numStr = normalized.slice(start, i);
      if (!NUMBER_TOKEN_RE.test(numStr)) {
        return null;
      }
      const numVal = Number(numStr);
      if (!Number.isFinite(numVal)) {
        return null;
      }
      tokens.push({ type: "NUM", value: numVal });
    } else {
      return null;
    }

    if (tokens.length > MAX_EXPR_TOKENS) {
      return null;
    }
  }

  if (tokens.length === 0) {
    return null;
  }

  let pos = 0;
  let depth = 0;

  function parseExpr() {
    let acc = parseTerm();
    if (acc === null) {
      return null;
    }
    while (pos < tokens.length && (tokens[pos].type === "+" || tokens[pos].type === "-")) {
      const op = tokens[pos].type;
      pos += 1;
      const rhs = parseTerm();
      if (rhs === null) {
        return null;
      }
      acc = op === "+" ? acc + rhs : acc - rhs;
      if (!Number.isFinite(acc)) {
        return null;
      }
    }
    return acc;
  }

  function parseTerm() {
    let acc = parseUnary();
    if (acc === null) {
      return null;
    }
    while (pos < tokens.length && (tokens[pos].type === "*" || tokens[pos].type === "/")) {
      const op = tokens[pos].type;
      pos += 1;
      const rhs = parseUnary();
      if (rhs === null) {
        return null;
      }
      if (op === "/") {
        if (Math.abs(rhs) < DIV_ZERO_EPS) {
          return null;
        }
        acc = acc / rhs;
      } else {
        acc = acc * rhs;
      }
      if (!Number.isFinite(acc)) {
        return null;
      }
    }
    return acc;
  }

  function parseUnary() {
    let sign = 1;
    while (pos < tokens.length && (tokens[pos].type === "+" || tokens[pos].type === "-")) {
      if (tokens[pos].type === "-") {
        sign = -sign;
      }
      pos += 1;
    }
    const primary = parsePrimary();
    if (primary === null) {
      return null;
    }
    const val = sign * primary;
    return Number.isFinite(val) ? val : null;
  }

  function parsePrimary() {
    if (pos >= tokens.length) {
      return null;
    }
    const tok = tokens[pos];
    if (tok.type === "NUM") {
      pos += 1;
      return tok.value;
    }
    if (tok.type === "(") {
      depth += 1;
      if (depth > MAX_EXPR_DEPTH) {
        return null;
      }
      pos += 1;
      const val = parseExpr();
      if (val === null || pos >= tokens.length || tokens[pos].type !== ")") {
        return null;
      }
      pos += 1;
      depth -= 1;
      return val;
    }
    return null;
  }

  const result = parseExpr();
  if (result === null || pos !== tokens.length || !Number.isFinite(result)) {
    return null;
  }
  return result === 0 ? 0 : result;
}

/**
 * Parse a user-entered price or arithmetic expression together with the row's
 * +1 / -1 sign toggle. If the raw input begins with `-`, the expression's own
 * evaluated sign is honored. Returns a finite number (never -0) or `null` when
 * empty/invalid.
 */
export function parsePriceInput(raw, sign = 1) {
  const effectiveSign = sign < 0 ? -1 : 1;
  const evaluated = evaluateAmountExpression(raw);
  if (evaluated === null) {
    return null;
  }
  if (evaluated === 0) {
    return 0;
  }

  if (typeof raw === "string" && raw.trim().startsWith("-")) {
    return evaluated;
  }

  const signed = evaluated < 0 ? evaluated : evaluated * effectiveSign;
  return signed === 0 ? 0 : signed;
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

/**
 * Mirror `src/split_math.py::compute_direct_payment` on the client for direct
 * `!pm`-style `owe` and `payback` entries.
 */
export function computeClientDirectPayment({
  operation = "owe",
  payers = [],
  payee = "",
  amount = null,
  serviceCharge = false,
  validUsers = null,
  roundDp = 3,
} = {}) {
  const isPayback = operation === "payback";
  const errors = [];
  if (operation !== "owe" && operation !== "payback") {
    errors.push(`Unsupported payment operation: ${String(operation)}.`);
  }

  const validUserSet = Array.isArray(validUsers) ? new Set(validUsers) : null;

  const hasValidPayee =
    typeof payee === "string" &&
    payee.trim().length > 0 &&
    (!validUserSet || validUserSet.has(payee));

  if (!hasValidPayee) {
    errors.push(
      typeof payee === "string" && payee.trim().length > 0
        ? `Invalid payee: ${payee}.`
        : isPayback
          ? "Select who received it."
          : "Select who will get paid."
    );
  }

  const uniquePayers = [];
  const seenPayers = new Set();
  let hasUnknownPayer = false;

  if (Array.isArray(payers)) {
    for (const payer of payers) {
      if (typeof payer !== "string" || !payer.trim()) {
        hasUnknownPayer = true;
        continue;
      }
      if (validUserSet && !validUserSet.has(payer)) {
        hasUnknownPayer = true;
        continue;
      }
      if (!seenPayers.has(payer)) {
        seenPayers.add(payer);
        uniquePayers.push(payer);
      }
    }
  }

  if (hasUnknownPayer) {
    errors.push("Remove unknown payers.");
  } else if (uniquePayers.length === 0) {
    errors.push(
      isPayback
        ? "Select at least one person who paid back."
        : "Select at least one person who needs to pay."
    );
  }

  if (hasValidPayee && seenPayers.has(payee)) {
    errors.push(
      isPayback
        ? `${payee} cannot pay back themselves.`
        : `${payee} cannot owe themselves.`
    );
  }

  const evaluated = evaluateAmountExpression(amount);
  let finalAmount = 0;
  const amountErr = isPayback
    ? "Enter a positive payback amount."
    : "Enter a positive amount.";
  if (evaluated === null || evaluated <= 0) {
    errors.push(amountErr);
  } else {
    const multiplier = serviceCharge ? 1.1 : 1.0;
    const rounded = roundAmount(evaluated * multiplier, roundDp);
    if (!Number.isFinite(rounded) || rounded <= 0) {
      finalAmount = 0;
      errors.push(amountErr);
    } else {
      finalAmount = rounded;
    }
  }

  const ok =
    errors.length === 0 &&
    hasValidPayee &&
    uniquePayers.length > 0 &&
    Number.isFinite(finalAmount) &&
    finalAmount > 0;

  return {
    ok,
    operation: isPayback ? "payback" : "owe",
    payers: uniquePayers,
    payee: hasValidPayee ? payee : "",
    amount: finalAmount,
    errors,
  };
}

/**
 * Mirror `src/split_math.py::compute_payback` on the client for instant preview
 * and inline validation before submission.
 */
export function computeClientPayback({
  payers = [],
  payee = "",
  amount = null,
  serviceCharge = false,
  validUsers = null,
  roundDp = 3,
} = {}) {
  const res = computeClientDirectPayment({
    operation: "payback",
    payers,
    payee,
    amount,
    serviceCharge,
    validUsers,
    roundDp,
  });
  return {
    ok: res.ok,
    payers: res.payers,
    payee: res.payee,
    amount: res.amount,
    errors: res.errors,
  };
}

/**
 * Apply a scope (ledger/group) switch across mixed `direct`, `owe`, and `payback` entries:
 * prunes non-members from every entry's payers/payee/item owners without mutating
 * input entries, and updates entry currencies that matched `prevBaseCurrency` while
 * preserving explicitly chosen foreign currencies.
 */
export function applyScopeChangeToEntries({
  scope,
  prevBaseCurrency = "",
  entries = [],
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
  const prevBase =
    typeof prevBaseCurrency === "string"
      ? prevBaseCurrency.trim().toUpperCase()
      : "";
  const fallbackPayer =
    typeof safeScope.defaultPayer === "string" &&
    userSet.has(safeScope.defaultPayer)
      ? safeScope.defaultPayer
      : "";

  const nextEntries = Array.isArray(entries)
    ? entries.map((entry) => {
        const entryCur =
          typeof entry?.currency === "string"
            ? entry.currency.trim().toUpperCase()
            : "";
        const nextCurrency =
          !entryCur || (prevBase && entryCur === prevBase)
            ? unifiedCurrency
            : entryCur;

        if (entry?.type === "payback" || entry?.type === "direct") {
          const nextPayers = Array.isArray(entry.payers)
            ? entry.payers.filter((payer) => userSet.has(payer))
            : [];
          const nextPayee =
            typeof entry.payee === "string" && userSet.has(entry.payee)
              ? entry.payee
              : "";
          return {
            ...entry,
            currency: nextCurrency,
            payers: nextPayers,
            payee: nextPayee,
          };
        }

        const nextPayer =
          typeof entry?.payer === "string" && userSet.has(entry.payer)
            ? entry.payer
            : fallbackPayer;
        const nextItems = Array.isArray(entry?.items)
          ? entry.items.map((item) => ({
              ...item,
              owners: Array.isArray(item?.owners)
                ? item.owners.filter((owner) => userSet.has(owner))
                : [],
            }))
          : [];

        return {
          ...entry,
          currency: nextCurrency,
          payer: nextPayer,
          items: nextItems,
        };
      })
    : [];

  return {
    ledgerId,
    users,
    unifiedCurrency,
    entries: nextEntries,
  };
}

/**
 * Validate and summarize a mixed batch of `direct`, `owe`, and `payback` entries.
 * Fails if entries is empty, exceeds `MAX_BATCH_ENTRIES`, or if any entry has errors.
 */
export function computeBatchSummary({
  entries = [],
  validUsers = null,
  roundDp = 3,
} = {}) {
  const entryResults = [];
  const transfers = [];
  const errors = [];

  if (!Array.isArray(entries) || entries.length === 0) {
    errors.push("Add at least one payment entry.");
    return { ok: false, entryResults, transfers, errors };
  }

  if (entries.length > MAX_BATCH_ENTRIES) {
    errors.push(
      `A maximum of ${MAX_BATCH_ENTRIES} payment entries is allowed per batch.`
    );
  }

  const multiEntry = entries.length > 1;

  entries.forEach((entry, index) => {
    const rawType = entry?.type;
    const currency =
      typeof entry?.currency === "string" && entry.currency.trim()
        ? entry.currency.trim().toUpperCase()
        : "";

    if (rawType === "direct") {
      const op = entry?.operation === "payback" ? "payback" : "owe";
      const res = computeClientDirectPayment({
        operation: entry?.operation ?? "owe",
        payers: entry?.payers,
        payee: entry?.payee,
        amount: entry?.amount,
        serviceCharge: Boolean(entry?.serviceCharge),
        validUsers,
        roundDp,
      });
      entryResults.push({ index, type: "direct", currency, ...res });
      if (res.ok) {
        for (const payer of res.payers) {
          transfers.push({
            entryIndex: index,
            type: op,
            from: payer,
            to: res.payee,
            amount: res.amount,
            currency,
          });
        }
      } else {
        for (const msg of res.errors) {
          errors.push(multiEntry ? `Payment #${index + 1}: ${msg}` : msg);
        }
      }
      return;
    }

    if (rawType === "payback") {
      const res = computeClientPayback({
        payers: entry?.payers,
        payee: entry?.payee,
        amount: entry?.amount,
        serviceCharge: Boolean(entry?.serviceCharge),
        validUsers,
        roundDp,
      });
      entryResults.push({ index, type: "payback", currency, ...res });
      if (res.ok) {
        for (const payer of res.payers) {
          transfers.push({
            entryIndex: index,
            type: "payback",
            from: payer,
            to: res.payee,
            amount: res.amount,
            currency,
          });
        }
      } else {
        for (const msg of res.errors) {
          errors.push(multiEntry ? `Payment #${index + 1}: ${msg}` : msg);
        }
      }
      return;
    }

    if (rawType !== "owe" && rawType !== undefined) {
      const msg = `Unsupported payment type: ${String(rawType)}.`;
      entryResults.push({
        index,
        type: String(rawType),
        currency,
        ok: false,
        errors: [msg],
      });
      errors.push(multiEntry ? `Payment #${index + 1}: ${msg}` : msg);
      return;
    }

    const normalizedItems = Array.isArray(entry?.items)
      ? entry.items.map((item) => {
          if (typeof item?.price === "string") {
            return {
              ...item,
              price: parsePriceInput(item.price, item?.sign ?? 1),
            };
          }
          return item;
        })
      : [];

    const res = computeClientSplit({
      payer: entry?.payer,
      serviceCharge: Boolean(entry?.serviceCharge),
      items: normalizedItems,
      validUsers,
      roundDp,
    });
    entryResults.push({ index, type: "owe", currency, ...res });
    if (res.ok) {
      for (const { debtor, amount } of res.debtors) {
        transfers.push({
          entryIndex: index,
          type: "owe",
          from: debtor,
          to: entry.payer,
          amount,
          currency,
        });
      }
    } else {
      for (const msg of res.errors) {
        errors.push(multiEntry ? `Payment #${index + 1}: ${msg}` : msg);
      }
    }
  });

  const ok =
    errors.length === 0 &&
    entryResults.length > 0 &&
    entryResults.every((res) => res.ok) &&
    transfers.length > 0;

  return {
    ok,
    entryResults,
    transfers,
    errors,
  };
}


