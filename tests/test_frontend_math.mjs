import assert from "node:assert/strict";
import test from "node:test";
import {
  MAX_BATCH_ENTRIES,
  applyScopeChange,
  applyScopeChangeToEntries,
  computeBatchSummary,
  computeClientDirectPayment,
  computeClientPayback,
  computeClientSplit,
  evaluateAmountExpression,
  parsePriceInput,
  roundAmount,
} from "../frontend/math.js";

test("parsePriceInput handles sign toggle and typed minus", () => {
  assert.equal(parsePriceInput("20.5", -1), -20.5);
  assert.equal(parsePriceInput("-20.5", 1), -20.5);
  assert.equal(parsePriceInput("-20.5", -1), -20.5);
  assert.equal(parsePriceInput("0", 1), 0);
  assert.equal(parsePriceInput("", 1), null);
  assert.equal(parsePriceInput("abc", 1), null);
});

test("parsePriceInput handles whitespace, plus sign, decimals, and edge inputs", () => {
  assert.equal(parsePriceInput("  42.25 ", 1), 42.25);
  assert.equal(parsePriceInput(" +15.5 ", -1), -15.5);
  assert.equal(parsePriceInput("0", -1), 0);
  assert.equal(Object.is(parsePriceInput("0", -1), -0), false);
  assert.equal(parsePriceInput("   ", 1), null);
  assert.equal(parsePriceInput("-", 1), null);
  assert.equal(parsePriceInput(".", 1), null);
  assert.equal(parsePriceInput("Infinity", 1), null);
  assert.equal(parsePriceInput("NaN", 1), null);
  assert.equal(parsePriceInput("12e2", 1), null);
  assert.equal(parsePriceInput(null, 1), null);
  assert.equal(parsePriceInput(undefined, 1), null);
});

test("computeClientSplit matches server split math with SC and payer exclusion", () => {
  const res = computeClientSplit({
    payer: "jaga",
    serviceCharge: true,
    items: [
      { name: "Ramen", price: 98, owners: ["jaga", "larry"] },
      { name: "Gyoza", price: 42, owners: ["larry", "741"] },
    ],
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.debtors, [
    { debtor: "741", amount: 23.1 },
    { debtor: "larry", amount: 77 },
  ]);
  assert.equal(res.totalOwed, 100.1);
  assert.equal(res.itemErrors.size, 0);
  assert.deepEqual(res.negativeDebtors, []);
  assert.deepEqual(res.errors, []);
});

test("computeClientSplit handles negative discounts and skips zero-net debtors", () => {
  const res = computeClientSplit({
    payer: "jaga",
    serviceCharge: false,
    items: [
      { name: "Tea", price: 50, owners: ["larry"] },
      { name: "Coupon", price: -50, owners: ["larry"] },
      { name: "Cake", price: 40, owners: ["741"] },
    ],
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.debtors, [{ debtor: "741", amount: 40 }]);
  assert.equal(res.totalOwed, 40);
});

test("computeClientSplit cancels near-zero floating point totals", () => {
  const res = computeClientSplit({
    payer: "jaga",
    serviceCharge: false,
    items: [
      { name: "A", price: 0.1, owners: ["larry"] },
      { name: "B", price: 0.2, owners: ["larry"] },
      { name: "Discount", price: -0.3, owners: ["larry"] },
      { name: "Cake", price: 40, owners: ["741"] },
    ],
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.debtors, [{ debtor: "741", amount: 40 }]);
  assert.equal(res.totalOwed, 40);
});

test("computeClientSplit blocks submit when a debtor net total is negative", () => {
  const res = computeClientSplit({
    payer: "jaga",
    serviceCharge: false,
    items: [
      { name: "Snack", price: 20, owners: ["larry"] },
      { name: "Huge Discount", price: -50, owners: ["larry"] },
    ],
  });
  assert.equal(res.ok, false);
  assert.equal(res.negativeDebtors[0].debtor, "larry");
  assert.equal(res.negativeDebtors[0].amount, -30);
  assert.ok(res.errors.some((msg) => msg.includes("larry")));
});

test("computeClientSplit flags zero-price and zero-owner items", () => {
  const res = computeClientSplit({
    payer: "jaga",
    serviceCharge: false,
    items: [
      { name: "Bad Price", price: 0, owners: ["larry"] },
      { name: "No Owner", price: 15, owners: [] },
    ],
  });
  assert.equal(res.ok, false);
  assert.ok(res.itemErrors.has(0));
  assert.ok(res.itemErrors.has(1));
});

test("computeClientSplit deduplicates owners and rounds to 3 d.p.", () => {
  const res = computeClientSplit({
    payer: "jaga",
    serviceCharge: true,
    items: [
      { name: "Sushi", price: 100, owners: ["larry", "larry", "741", "sdr"] },
    ],
  });
  assert.equal(res.ok, true);
  assert.deepEqual(res.debtors, [
    { debtor: "741", amount: 36.667 },
    { debtor: "larry", amount: 36.667 },
    { debtor: "sdr", amount: 36.667 },
  ]);
  assert.equal(res.totalOwed, 110.001);
});

test("computeClientSplit validates payer, validUsers, empty items, and positive debtor requirement", () => {
  const noPayer = computeClientSplit({
    payer: "",
    serviceCharge: false,
    items: [{ name: "Tea", price: 20, owners: ["larry"] }],
  });
  assert.equal(noPayer.ok, false);
  assert.ok(noPayer.errors.length > 0);

  const invalidPayer = computeClientSplit({
    payer: "ghost",
    serviceCharge: false,
    validUsers: ["jaga", "larry"],
    items: [{ name: "Tea", price: 20, owners: ["larry"] }],
  });
  assert.equal(invalidPayer.ok, false);

  const unknownOwner = computeClientSplit({
    payer: "jaga",
    serviceCharge: false,
    validUsers: ["jaga", "larry"],
    items: [{ name: "Tea", price: 20, owners: ["ghost"] }],
  });
  assert.equal(unknownOwner.ok, false);
  assert.ok(unknownOwner.itemErrors.has(0));

  const emptyItems = computeClientSplit({
    payer: "jaga",
    serviceCharge: false,
    items: [],
  });
  assert.equal(emptyItems.ok, false);

  const onlyPayer = computeClientSplit({
    payer: "jaga",
    serviceCharge: false,
    items: [{ name: "Solo", price: 80, owners: ["jaga"] }],
  });
  assert.equal(onlyPayer.ok, false);
  assert.deepEqual(onlyPayer.debtors, []);

  const allZeroNet = computeClientSplit({
    payer: "jaga",
    serviceCharge: false,
    items: [
      { name: "Tea", price: 50, owners: ["larry"] },
      { name: "Voucher", price: -50, owners: ["larry"] },
    ],
  });
  assert.equal(allZeroNet.ok, false);
  assert.deepEqual(allZeroNet.debtors, []);
});

test("applyScopeChange updates ledgerId, unifiedCurrency, prunes non-member owners, and falls back payer", () => {
  const originalItems = [
    { uid: "item_1", name: "Ramen", price: 1000, owners: ["jaga", "larry", "741"] },
    { uid: "item_2", name: "Sake", price: 500, owners: ["741"] },
  ];
  const japanScope = {
    ledgerId: "grp-japan",
    name: "japan",
    isMain: false,
    baseCurrency: "JPY",
    users: ["jaga", "larry"],
    defaultPayer: "jaga",
  };

  // Switching when currentPayer is outside new scope -> falls back to scope.defaultPayer
  const switched = applyScopeChange({
    scope: japanScope,
    currentPayer: "741",
    items: originalItems,
  });

  assert.equal(switched.ledgerId, "grp-japan");
  assert.equal(switched.unifiedCurrency, "JPY");
  assert.deepEqual(switched.users, ["jaga", "larry"]);
  assert.equal(switched.payer, "jaga");
  assert.deepEqual(switched.items[0].owners, ["jaga", "larry"]);
  assert.deepEqual(switched.items[1].owners, []);
  // Original items are not mutated
  assert.deepEqual(originalItems[0].owners, ["jaga", "larry", "741"]);
  assert.deepEqual(originalItems[1].owners, ["741"]);

  // Client split blocks submission because item_2 now has no owners
  const splitAfterPrune = computeClientSplit({
    payer: switched.payer,
    serviceCharge: false,
    items: switched.items,
    validUsers: switched.users,
  });
  assert.equal(splitAfterPrune.ok, false);
  assert.ok(splitAfterPrune.itemErrors.has(1));

  // Switching when currentPayer IS in new scope preserves currentPayer
  const keptPayer = applyScopeChange({
    scope: japanScope,
    currentPayer: "larry",
    items: originalItems,
  });
  assert.equal(keptPayer.payer, "larry");

  // Switching when both currentPayer and defaultPayer are unavailable -> resets payer to ""
  const clearedPayer = applyScopeChange({
    scope: {
      ledgerId: "grp-uk",
      name: "uk",
      isMain: false,
      baseCurrency: "GBP",
      users: ["larry", "tom"],
      defaultPayer: null,
    },
    currentPayer: "jaga",
    items: originalItems,
  });
  assert.equal(clearedPayer.ledgerId, "grp-uk");
  assert.equal(clearedPayer.unifiedCurrency, "GBP");
  assert.equal(clearedPayer.payer, "");
  assert.deepEqual(clearedPayer.items[0].owners, ["larry"]);
  assert.deepEqual(clearedPayer.items[1].owners, []);
});

test("evaluateAmountExpression evaluates valid arithmetic and full-width parens", () => {
  assert.equal(evaluateAmountExpression("120+35"), 155);
  assert.equal(evaluateAmountExpression("300/2 - 10*3"), 120);
  assert.equal(evaluateAmountExpression("（100+20）/2"), 60);
  assert.equal(evaluateAmountExpression("  -12.5 + 2.5 "), -10);
  assert.equal(evaluateAmountExpression(42.5), 42.5);
  assert.equal(evaluateAmountExpression(".5 + .5"), 1);
  assert.equal(evaluateAmountExpression("+10 * -2"), -20);
  assert.equal(evaluateAmountExpression("--5"), 5);
  assert.equal(evaluateAmountExpression("(".repeat(16) + "1" + ")".repeat(16)), 1);
  assert.equal(evaluateAmountExpression("-0"), 0);
  assert.equal(Object.is(evaluateAmountExpression("-0"), -0), false);
});

test("evaluateAmountExpression rejects invalid and adversarial inputs", () => {
  const badInputs = [
    "",
    "   ",
    "10/(5-5)",
    "10 / 0.0000000000001",
    "((1+2)",
    "1+2)",
    "()",
    "1.2.3",
    ".",
    "1.",
    "1 2",
    "(1+2)(3+4)",
    "abc",
    "1e3",
    "12e2",
    "1e309",
    "1**2",
    "1+".repeat(35) + "1",
    "1+".repeat(32) + "1",
    "(".repeat(17) + "1" + ")".repeat(17),
    "(".repeat(20) + "1" + ")".repeat(20),
    "1" + "+1".repeat(60),
    "1".repeat(101),
    true,
    false,
    null,
    undefined,
    Infinity,
    -Infinity,
    NaN,
  ];
  for (const bad of badInputs) {
    assert.equal(evaluateAmountExpression(bad), null, `Expected null for ${String(bad)}`);
  }
});

test("parsePriceInput supports arithmetic expressions with sign toggle", () => {
  assert.equal(parsePriceInput("100+20", 1), 120);
  assert.equal(parsePriceInput("100+20", -1), -120);
  assert.equal(parsePriceInput("-100+20", 1), -80);
  assert.equal(parsePriceInput("-100+20", -1), -80);
  assert.equal(parsePriceInput("-100+150", 1), 50);
  assert.equal(parsePriceInput("20-50", 1), -30);
  assert.equal(parsePriceInput("20-50", -1), -30);
  assert.equal(parsePriceInput("（100+20）/2", -1), -60);
  assert.equal(parsePriceInput("50-50", -1), 0);
  assert.equal(Object.is(parsePriceInput("50-50", -1), -0), false);
  assert.equal(parsePriceInput("10/(5-5)", 1), null);
});

test("computeClientPayback validates dedup, SC +10%, self-payback, and non-positive amounts", () => {
  const valid = computeClientPayback({
    payers: ["larry", "741", "larry"],
    payee: "jaga",
    amount: "100+50",
    serviceCharge: true,
    validUsers: ["jaga", "larry", "741"],
    roundDp: 3,
  });
  assert.equal(valid.ok, true);
  assert.deepEqual(valid.payers, ["larry", "741"]);
  assert.equal(valid.payee, "jaga");
  assert.equal(valid.amount, 165);
  assert.deepEqual(valid.errors, []);

  const selfPayback = computeClientPayback({
    payers: ["larry", "jaga"],
    payee: "jaga",
    amount: 50,
    serviceCharge: false,
    validUsers: ["jaga", "larry"],
  });
  assert.equal(selfPayback.ok, false);
  assert.ok(selfPayback.errors.length > 0);

  const negative = computeClientPayback({
    payers: ["larry"],
    payee: "jaga",
    amount: "-10",
    serviceCharge: false,
    validUsers: ["jaga", "larry"],
  });
  assert.equal(negative.ok, false);

  const zeroExpr = computeClientPayback({
    payers: ["larry"],
    payee: "jaga",
    amount: "50-50",
    serviceCharge: false,
    validUsers: ["jaga", "larry"],
  });
  assert.equal(zeroExpr.ok, false);

  const unknownUser = computeClientPayback({
    payers: ["ghost"],
    payee: "jaga",
    amount: 50,
    serviceCharge: false,
    validUsers: ["jaga", "larry"],
  });
  assert.equal(unknownUser.ok, false);

  const overflowAfterRound = computeClientPayback({
    payers: ["larry"],
    payee: "jaga",
    amount: 1e306,
    serviceCharge: false,
    validUsers: ["jaga", "larry"],
    roundDp: 3,
  });
  assert.equal(overflowAfterRound.ok, false);
  assert.equal(overflowAfterRound.amount, 0);
  assert.ok(overflowAfterRound.errors.length > 0);
});

test("applyScopeChangeToEntries prunes non-members across mixed entries and preserves explicit foreign currency", () => {
  const originalEntries = [
    {
      id: "e1",
      type: "owe",
      payer: "741",
      currency: "HKD",
      serviceCharge: false,
      items: [
        { uid: "i1", name: "Ramen", price: 100, owners: ["jaga", "larry", "741"] },
        { uid: "i2", name: "Tea", price: 20, owners: ["741"] },
      ],
    },
    {
      id: "e2",
      type: "owe",
      payer: "larry",
      currency: "JPY",
      serviceCharge: true,
      items: [{ uid: "i3", name: "Sushi", price: 1000, owners: ["jaga", "larry"] }],
    },
    {
      id: "e3",
      type: "payback",
      payers: ["larry", "741"],
      payee: "741",
      amount: "50+25",
      currency: "HKD",
      serviceCharge: false,
    },
    {
      id: "e4",
      type: "payback",
      payers: ["larry"],
      payee: "jaga",
      amount: "2000",
      currency: "JPY",
      serviceCharge: false,
    },
  ];

  const switched = applyScopeChangeToEntries({
    scope: {
      ledgerId: "grp-us",
      name: "us-trip",
      baseCurrency: "USD",
      users: ["jaga", "larry"],
      defaultPayer: "jaga",
    },
    prevBaseCurrency: "HKD",
    entries: originalEntries,
  });

  assert.equal(switched.ledgerId, "grp-us");
  assert.deepEqual(switched.users, ["jaga", "larry"]);
  assert.equal(switched.unifiedCurrency, "USD");

  // Owe entry #1: payer "741" pruned -> falls back to defaultPayer "jaga"; currency HKD -> USD
  assert.equal(switched.entries[0].payer, "jaga");
  assert.equal(switched.entries[0].currency, "USD");
  assert.deepEqual(switched.entries[0].items[0].owners, ["jaga", "larry"]);
  assert.deepEqual(switched.entries[0].items[1].owners, []);

  // Owe entry #2: payer "larry" kept; explicit foreign currency JPY preserved
  assert.equal(switched.entries[1].payer, "larry");
  assert.equal(switched.entries[1].currency, "JPY");

  // Payback entry #3: non-member "741" pruned from payers & payee; currency HKD -> USD
  assert.deepEqual(switched.entries[2].payers, ["larry"]);
  assert.equal(switched.entries[2].payee, "");
  assert.equal(switched.entries[2].currency, "USD");

  // Payback entry #4: explicit foreign currency JPY preserved
  assert.deepEqual(switched.entries[3].payers, ["larry"]);
  assert.equal(switched.entries[3].payee, "jaga");
  assert.equal(switched.entries[3].currency, "JPY");

  // Original entries not mutated
  assert.deepEqual(originalEntries[0].items[0].owners, ["jaga", "larry", "741"]);
  assert.deepEqual(originalEntries[2].payers, ["larry", "741"]);
  assert.equal(originalEntries[2].payee, "741");
});

test("computeBatchSummary combines owe and payback transfers and fails on invalid entries or > max entries", () => {
  assert.equal(MAX_BATCH_ENTRIES, 15);
  assert.equal(roundAmount(1.005, 2), 1.01);

  const valid = computeBatchSummary({
    validUsers: ["jaga", "larry", "741"],
    roundDp: 3,
    entries: [
      {
        type: "owe",
        payer: "jaga",
        currency: "JPY",
        serviceCharge: true,
        items: [
          { name: "Ramen", price: "100+20", owners: ["jaga", "larry"] },
          { name: "Coupon", price: -20, owners: ["larry"] },
        ],
      },
      {
        type: "payback",
        payers: ["larry", "741"],
        payee: "jaga",
        amount: "25*2",
        currency: "HKD",
        serviceCharge: false,
      },
    ],
  });

  assert.equal(valid.ok, true);
  assert.equal(valid.entryResults.length, 2);
  assert.deepEqual(valid.errors, []);
  assert.deepEqual(valid.transfers, [
    { entryIndex: 0, type: "owe", from: "larry", to: "jaga", amount: 44, currency: "JPY" },
    { entryIndex: 1, type: "payback", from: "larry", to: "jaga", amount: 50, currency: "HKD" },
    { entryIndex: 1, type: "payback", from: "741", to: "jaga", amount: 50, currency: "HKD" },
  ]);

  const partialError = computeBatchSummary({
    validUsers: ["jaga", "larry"],
    entries: [
      {
        type: "owe",
        payer: "jaga",
        currency: "HKD",
        serviceCharge: false,
        items: [{ name: "Lunch", price: 100, owners: ["larry"] }],
      },
      {
        type: "payback",
        payers: ["jaga"],
        payee: "jaga",
        amount: 50,
        currency: "HKD",
        serviceCharge: false,
      },
    ],
  });
  assert.equal(partialError.ok, false);
  assert.equal(partialError.entryResults[0].ok, true);
  assert.equal(partialError.entryResults[1].ok, false);
  assert.ok(partialError.errors.length > 0);

  const empty = computeBatchSummary({ entries: [], validUsers: ["jaga", "larry"] });
  assert.equal(empty.ok, false);

  const tooMany = computeBatchSummary({
    validUsers: ["jaga", "larry"],
    entries: Array.from({ length: MAX_BATCH_ENTRIES + 1 }, () => ({
      type: "payback",
      payers: ["larry"],
      payee: "jaga",
      amount: 10,
      currency: "HKD",
      serviceCharge: false,
    })),
  });
  assert.equal(tooMany.ok, false);
  assert.ok(tooMany.errors.some((e) => e.includes("15")));
});

test("computeClientDirectPayment and computeBatchSummary support !pm-style direct owe and payback entries", () => {
  const directOwe = computeClientDirectPayment({
    operation: "owe",
    payers: ["1", "3", "1"],
    payee: "2",
    amount: "100*0.85",
    serviceCharge: true,
    validUsers: ["1", "2", "3"],
  });
  assert.equal(directOwe.ok, true);
  assert.equal(directOwe.operation, "owe");
  assert.deepEqual(directOwe.payers, ["1", "3"]);
  assert.equal(directOwe.payee, "2");
  assert.equal(directOwe.amount, 93.5);

  const selfOwe = computeClientDirectPayment({
    operation: "owe",
    payers: ["2"],
    payee: "2",
    amount: "10",
    validUsers: ["1", "2"],
  });
  assert.equal(selfOwe.ok, false);
  assert.ok(selfOwe.errors.some((e) => e.includes("cannot owe themselves")));

  const missingOwe = computeClientDirectPayment({
    operation: "owe",
    payers: [],
    payee: "",
    amount: "",
    validUsers: ["1", "2"],
  });
  assert.equal(missingOwe.ok, false);
  assert.ok(missingOwe.errors.some((e) => e.includes("who needs to pay")));
  assert.ok(missingOwe.errors.some((e) => e.includes("who will get paid")));

  const batch = computeBatchSummary({
    validUsers: ["1", "2", "3"],
    entries: [
      {
        type: "direct",
        operation: "owe",
        payers: ["1", "3"],
        payee: "2",
        amount: "1",
        currency: "HKD",
        serviceCharge: false,
      },
      {
        type: "direct",
        operation: "payback",
        payers: ["1"],
        payee: "2",
        amount: "10",
        currency: "HKD",
        serviceCharge: false,
      },
    ],
  });
  assert.equal(batch.ok, true);
  assert.deepEqual(batch.transfers, [
    { entryIndex: 0, type: "owe", from: "1", to: "2", amount: 1, currency: "HKD" },
    { entryIndex: 0, type: "owe", from: "3", to: "2", amount: 1, currency: "HKD" },
    { entryIndex: 1, type: "payback", from: "1", to: "2", amount: 10, currency: "HKD" },
  ]);

  const switched = applyScopeChangeToEntries({
    scope: { ledgerId: "g1", baseCurrency: "JPY", users: ["1", "2"], defaultPayer: "2" },
    prevBaseCurrency: "HKD",
    entries: [
      { type: "direct", operation: "owe", payers: ["1", "3"], payee: "3", currency: "HKD" },
      { type: "direct", operation: "payback", payers: ["1"], payee: "2", currency: "USD" },
    ],
  });
  assert.deepEqual(switched.entries[0].payers, ["1"]);
  assert.equal(switched.entries[0].payee, "");
  assert.equal(switched.entries[0].currency, "JPY");
  assert.equal(switched.entries[1].currency, "USD");
});



