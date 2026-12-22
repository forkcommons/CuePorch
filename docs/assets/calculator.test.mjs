import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const calc = require("./calculator.js");

const FIXED_DATE = new Date(Date.UTC(2026, 11, 1));

function calculateDefaults(scenario, overrides = {}) {
  const inputs = Object.assign(calc.cloneDefaults(scenario), overrides);
  return calc.calculate(inputs, scenario, { startDate: FIXED_DATE });
}

const EXPECTED_DEFAULTS = {
  existing: {
    commVideoHosting: 400,
    commLiveStudio: 249,
    commReview: 110,
    commWebinars: 98,
    commMultistream: 199,
    commOther: 96,
    storageTb: 12,
    storageGrowthPct: 15,
    storageCostPerTbMonth: 0,
    hardwareCost: 0,
    depreciationYears: 5,
    hostingMonthly: 15,
    bandwidthMonthly: 20,
    backupsMonthly: 83,
    adminHoursPerMonth: 2,
    adminHourlyRate: 45,
    retainedMonthly: 0
  },
  purchased: {
    commVideoHosting: 400,
    commLiveStudio: 249,
    commReview: 176,
    commWebinars: 265,
    commMultistream: 199,
    commOther: 150,
    storageTb: 16,
    storageGrowthPct: 20,
    storageCostPerTbMonth: 0,
    hardwareCost: 2200,
    depreciationYears: 4,
    hostingMonthly: 20,
    bandwidthMonthly: 30,
    backupsMonthly: 111,
    adminHoursPerMonth: 2.5,
    adminHourlyRate: 50,
    retainedMonthly: 0
  },
  cloud: {
    commVideoHosting: 71,
    commLiveStudio: 69,
    commReview: 39,
    commWebinars: 98,
    commMultistream: 39,
    commOther: 48,
    storageTb: 2,
    storageGrowthPct: 20,
    storageCostPerTbMonth: 7,
    hardwareCost: 0,
    depreciationYears: 3,
    hostingMonthly: 35,
    bandwidthMonthly: 15,
    backupsMonthly: 14,
    adminHoursPerMonth: 1.5,
    adminHourlyRate: 45,
    retainedMonthly: 0
  }
};

test("1. Published December 2026 preset defaults and descriptions match exactly", () => {
  assert.deepEqual(calc.SCENARIO_IDS, ["existing", "purchased", "cloud"]);
  assert.equal(calc.DEFAULT_SCENARIO, "existing");

  for (const id of calc.SCENARIO_IDS) {
    assert.deepEqual(calc.cloneDefaults(id), EXPECTED_DEFAULTS[id], `${id} defaults`);
    assert.equal(Object.keys(calc.cloneDefaults(id)).length, calc.FIELD_KEYS.length);
  }

  assert.equal(
    calc.SCENARIOS.existing.description,
    "Runs on an existing server, workstation, or NAS you already own. Benchmarks published annual business-tier commercial plans (Dec 2026) against $0 new hardware, real Backblaze B2 off-site backups ($6.95/TB/mo), BunnyCDN delivery, electricity, and paid IT upkeep."
  );
  assert.equal(
    calc.SCENARIOS.purchased.description,
    "Buys a dedicated mini-server and dual 16 TB enterprise NAS drives in RAID-1 upfront ($2,200 depreciated over 4 years), benchmarked against published Dec 2026 business-tier commercial plans with real Backblaze B2 off-site backups, BunnyCDN delivery, electricity, and paid IT upkeep."
  );
  assert.equal(
    calc.SCENARIOS.cloud.description,
    "Rents an 8 GB cloud VPS (e.g., Hetzner), Backblaze B2 object storage & off-site backups ($6.95/TB/mo), and BunnyCDN delivery with $0 upfront hardware, benchmarked against published Dec 2026 pro/individual commercial plans. Zero out tools you don't pay for to see when commercial SaaS costs less."
  );
});

test("2. Existing hardware default scenario totals and break-even match the published table", () => {
  const res = calculateDefaults("existing");

  assert.equal(res.monthlySummary.commercialMonthly, 1152);
  assert.equal(res.monthlySummary.year1OperatingMonthly, 208);
  assert.equal(res.monthlySummary.year1StorageMonthly, 0);

  assert.equal(res.totals.year1.commercial, 13824);
  assert.equal(res.totals.year1.selfHosted, 2496);
  assert.equal(res.totals.year1.savings, 11328);
  assert.equal(res.totals.year3.commercial, 41472);
  assert.equal(res.totals.year3.selfHosted, 7488);
  assert.equal(res.totals.year3.savings, 33984);
  assert.equal(res.totals.year5.commercial, 69120);
  assert.equal(res.totals.year5.selfHosted, 12480);
  assert.equal(res.totals.year5.savings, 56640);

  assert.equal(res.verdict, "self_hosted_cheaper");
  assert.equal(res.y3Verdict, "self_hosted_cheaper");
  assert.equal(res.breakEvenMonth, 1);
  assert.match(res.breakEvenLabel, /^Month 1 /);
  assert.deepEqual(
    res.yearly.map((row) => row.storageTb),
    [12, 13.8, 15.87, 18.25, 20.99]
  );
});

test("3. Purchased hardware default scenario totals, depreciation, and 2,200 upfront match", () => {
  const res = calculateDefaults("purchased");

  assert.equal(res.monthlySummary.commercialMonthly, 1439);
  assert.equal(res.monthlySummary.year1OperatingMonthly, 286);
  assert.equal(res.hardware.upfrontCost, 2200);
  assert.equal(res.hardware.depreciationYears, 4);
  assert.equal(res.hardware.annualDepreciation, 550);
  assert.equal(res.hardware.monthlyDepreciation, 45.83);

  assert.equal(res.totals.year1.commercial, 17268);
  assert.equal(res.totals.year1.selfHosted, 5632);
  assert.equal(res.totals.year1.selfHostedAmortized, 3982);
  assert.equal(res.totals.year3.commercial, 51804);
  assert.equal(res.totals.year3.selfHosted, 12496);
  assert.equal(res.totals.year3.selfHostedAmortized, 11946);
  assert.equal(res.totals.year5.commercial, 86340);
  assert.equal(res.totals.year5.selfHosted, 19360);
  assert.equal(res.totals.year5.selfHostedAmortized, 19360);
  assert.equal(res.totals.year5.savings, 66980);

  assert.equal(res.verdict, "self_hosted_cheaper");
  assert.equal(res.breakEvenMonth, 2);
  assert.equal(res.monthly[46].selfHostedCashCumulative > res.monthly[46].selfHostedAmortizedCumulative, true);
  assert.equal(res.monthly[47].selfHostedCashCumulative, res.monthly[47].selfHostedAmortizedCumulative);
});

test("4. Cloud hosting default scenario totals and compound storage growth match", () => {
  const res = calculateDefaults("cloud");

  assert.equal(res.monthlySummary.commercialMonthly, 364);
  assert.equal(res.monthlySummary.year1OperatingMonthly, 145.5);
  assert.equal(res.monthlySummary.year1StorageMonthly, 14);

  assert.deepEqual(
    res.yearly.map((row) => row.storageTb),
    [2, 2.4, 2.88, 3.46, 4.15]
  );
  assert.deepEqual(
    res.yearly.map((row) => row.storageCostAnnual),
    [168, 201.6, 241.92, 290.3, 348.36]
  );

  assert.equal(res.totals.year1.commercial, 4368);
  assert.equal(res.totals.year1.selfHosted, 1746);
  assert.equal(res.totals.year1.savings, 2622);
  assert.equal(res.totals.year3.commercial, 13104);
  assert.equal(res.totals.year3.selfHosted, 5345.52);
  assert.equal(res.totals.year3.savings, 7758.48);
  assert.equal(res.totals.year5.commercial, 21840);
  assert.equal(res.totals.year5.selfHosted, 9140.19);
  assert.equal(res.totals.year5.savings, 12699.81);

  assert.equal(res.verdict, "self_hosted_cheaper");
  assert.equal(res.breakEvenMonth, 1);
});

test("5. Compound storage growth and depreciation convergence hold for custom inputs", () => {
  const res = calc.calculate(
    {
      commVideoHosting: 100,
      commLiveStudio: 0,
      commReview: 0,
      commWebinars: 0,
      commMultistream: 0,
      commOther: 0,
      storageTb: 10,
      storageGrowthPct: 20,
      storageCostPerTbMonth: 5,
      hardwareCost: 1200,
      depreciationYears: 2,
      hostingMonthly: 10,
      bandwidthMonthly: 10,
      backupsMonthly: 10,
      adminHoursPerMonth: 1,
      adminHourlyRate: 40,
      retainedMonthly: 0
    },
    "existing",
    { startDate: FIXED_DATE }
  );

  assert.deepEqual(
    res.yearly.map((row) => row.storageTb),
    [10, 12, 14.4, 17.28, 20.74]
  );
  assert.deepEqual(
    res.yearly.map((row) => row.storageCostAnnual),
    [600, 720, 864, 1036.8, 1244.16]
  );
  assert.equal(res.hardware.monthlyDepreciation, 50);
  assert.equal(res.monthly[11].selfHostedAmortizedCumulative < res.monthly[11].selfHostedCashCumulative, true);
  assert.equal(res.monthly[23].selfHostedCashCumulative, res.monthly[23].selfHostedAmortizedCumulative);
  assert.equal(res.monthly[59].selfHostedCashCumulative, res.monthly[59].selfHostedAmortizedCumulative);
});

test("6. Tiny commercial spend still honestly produces commercial_cheaper", () => {
  const res = calc.calculate(
    {
      commVideoHosting: 5,
      commLiveStudio: 0,
      commReview: 0,
      commWebinars: 0,
      commMultistream: 0,
      commOther: 0,
      storageTb: 0,
      storageGrowthPct: 0,
      storageCostPerTbMonth: 0,
      hardwareCost: 5000,
      depreciationYears: 5,
      hostingMonthly: 50,
      bandwidthMonthly: 20,
      backupsMonthly: 10,
      adminHoursPerMonth: 2,
      adminHourlyRate: 50,
      retainedMonthly: 0
    },
    "existing",
    { startDate: FIXED_DATE }
  );

  assert.equal(res.monthlySummary.commercialMonthly, 5);
  assert.equal(res.totals.year5.commercial, 300);
  assert.equal(res.totals.year5.selfHosted, 15800);
  assert.equal(res.totals.year5.savings, -15500);
  assert.equal(res.verdict, "commercial_cheaper");
  assert.equal(res.y3Verdict, "commercial_cheaper");
  assert.equal(res.breakEvenMonth, null);
  assert.equal(res.breakEvenLabel, "Does not break even within 5 years");
  assert.equal(res.verdictHeadline, "Commercial services are estimated to cost less");

  const cloudSmall = calculateDefaults("cloud", {
    commVideoHosting: 10,
    commLiveStudio: 0,
    commReview: 0,
    commWebinars: 0,
    commMultistream: 0,
    commOther: 0,
    storageTb: 0,
    storageCostPerTbMonth: 0
  });
  assert.equal(cloudSmall.verdict, "commercial_cheaper");
  assert.equal(cloudSmall.totals.year5.savings < 0, true);
});

test("7. Zero inputs produce the even verdict and zero totals", () => {
  const zeros = {};
  for (const key of calc.FIELD_KEYS) zeros[key] = 0;
  const res = calc.calculate(zeros, "existing", { startDate: FIXED_DATE });

  assert.equal(res.verdict, "even");
  assert.equal(res.y3Verdict, "even");
  assert.equal(res.breakEvenMonth, null);
  assert.equal(res.breakEvenLabel, "Even from Month 1 ($0 vs $0)");
  assert.equal(res.totals.year5.commercial, 0);
  assert.equal(res.totals.year5.selfHosted, 0);
  assert.equal(res.totals.year5.savings, 0);
});

test("8. Retained commercial subscriptions are counted in self-hosted operating cost", () => {
  const res = calculateDefaults("existing", { retainedMonthly: 1000 });

  assert.equal(res.monthlySummary.year1OperatingMonthly, 1208);
  assert.equal(res.totals.year1.selfHosted, 14496);
  assert.equal(res.totals.year3.selfHosted, 43488);
  assert.equal(res.totals.year5.selfHosted, 72480);
  assert.equal(res.totals.year5.savings, -3360);
  assert.equal(res.verdict, "commercial_cheaper");
  assert.equal(res.y3Verdict, "commercial_cheaper");
});

test("9. URL serialization round-trips and query parameters reject unsafe or out-of-range values", () => {
  const purchased = calc.cloneDefaults("purchased");
  const qs = calc.toQueryString("purchased", purchased);
  const roundTrip = calc.parseParams("?" + qs);
  assert.equal(roundTrip.scenario, "purchased");
  assert.deepEqual(roundTrip.inputs, purchased);
  assert.deepEqual(roundTrip.rejectedKeys, []);

  const invalid = calc.parseParams("?s=bogus&cv=-5&tb=abc&zz=1&cl=249&ah=999999");
  assert.equal(invalid.scenario, "existing");
  assert.deepEqual(invalid.inputs, Object.assign(calc.cloneDefaults("existing"), { commLiveStudio: 249 }));
  assert.deepEqual(invalid.rejectedKeys.slice().sort(), ["ah", "cv", "s", "tb", "zz"]);

  const clamped = calc.sanitizeInputs(
    { commVideoHosting: -10, adminHoursPerMonth: 5000, storageTb: "abc" },
    "existing"
  );
  assert.equal(clamped.commVideoHosting, 0);
  assert.equal(clamped.adminHoursPerMonth, 1000);
  assert.equal(clamped.storageTb, 12);
});

test("10. Currency formatting matches display rules used by the calculator", () => {
  assert.equal(calc.formatCurrency(56640), "$56,640");
  assert.equal(calc.formatCurrency(145.5), "$145.50");
  assert.equal(calc.formatCurrency(-1000), "-$1,000");
  assert.equal(calc.formatCurrency(0), "$0");
  assert.equal(calc.formatCurrency(1000, { showSign: true }), "+$1,000");
  assert.equal(calc.formatCurrency(Number.NaN), "$0");
});

test("11. Real-numbers table arithmetic matches the published benchmark columns", () => {
  const commercialMonthly = 400 + 249 + 199 + 110 + 98 + 96;
  assert.equal(commercialMonthly, 1152);
  assert.equal(commercialMonthly * 12, 13824);
  assert.equal(commercialMonthly * 36, 41472);
  assert.equal(commercialMonthly * 60, 69120);

  const existingMonthly = 83 + 20 + 15 + 2 * 45;
  assert.equal(existingMonthly, 208);
  assert.equal(existingMonthly * 12, 2496);
  assert.equal(existingMonthly * 36, 7488);
  assert.equal(existingMonthly * 60, 12480);
  assert.equal(69120 - 12480, 56640);
  assert.equal(Math.round((56640 / 69120) * 100), 82);

  const purchasedMonthly = 111 + 30 + 20 + 2.5 * 50;
  assert.equal(purchasedMonthly, 286);
  assert.equal(purchasedMonthly * 12 + 2200, 5632);
  assert.equal(purchasedMonthly * 36 + 2200, 12496);
  assert.equal(purchasedMonthly * 60 + 2200, 19360);
  assert.equal(69120 - 19360, 49760);
  assert.equal(Math.round((49760 / 69120) * 100), 72);

  const largerTeamCommercialMonthly = 400 + 249 + 176 + 265 + 199 + 150;
  assert.equal(largerTeamCommercialMonthly, 1439);
  assert.equal(largerTeamCommercialMonthly * 60, 86340);

  assert.equal(Math.round(12 * 6.95), 83);
  assert.equal(Math.round(16 * 6.95), 111);
  assert.equal(2 * 10, 20);
  assert.equal(3 * 10, 30);
});
