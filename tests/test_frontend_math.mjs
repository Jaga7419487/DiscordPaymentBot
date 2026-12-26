import assert from "node:assert/strict";
import test from "node:test";
import { computeClientSplit, parsePriceInput } from "../frontend/math.js";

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
