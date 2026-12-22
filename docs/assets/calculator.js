/* CuePorch 3-Scenario Self-Hosted Cost Calculator
 * Zero external dependencies. Exposes CuePorchCalculator in browsers and Node.
 * Defaults reflect published December 2026 annual-billed commercial rates and real
 * infrastructure benchmarks (editable to match your own invoices), not live vendor quotes.
 */
(function (root, factory) {
  "use strict";
  var api = factory();
  if (typeof module === "object" && module && module.exports) {
    module.exports = api;
  }
  if (typeof root === "object" && root) {
    root.CuePorchCalculator = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  var HORIZON_YEARS = 5;
  var HORIZON_MONTHS = 60;

  var FIELD_SPECS = {
    commVideoHosting: { param: "cv", label: "Video hosting", group: "commercial", min: 0, max: 50000, step: 1, unit: "$/mo" },
    commLiveStudio: { param: "cl", label: "Live production studio", group: "commercial", min: 0, max: 50000, step: 1, unit: "$/mo" },
    commReview: { param: "cr", label: "Video review & collaboration", group: "commercial", min: 0, max: 50000, step: 1, unit: "$/mo" },
    commWebinars: { param: "cw", label: "Webinars & virtual events", group: "commercial", min: 0, max: 50000, step: 1, unit: "$/mo" },
    commMultistream: { param: "cm", label: "Multistreaming", group: "commercial", min: 0, max: 50000, step: 1, unit: "$/mo" },
    commOther: { param: "co", label: "Transcription & other", group: "commercial", min: 0, max: 50000, step: 1, unit: "$/mo" },
    storageTb: { param: "tb", label: "Starting storage", group: "storage", min: 0, max: 10000, step: 0.5, unit: "TB" },
    storageGrowthPct: { param: "sg", label: "Annual storage growth", group: "storage", min: 0, max: 500, step: 1, unit: "%/yr" },
    storageCostPerTbMonth: { param: "sp", label: "Storage cost per TB", group: "storage", min: 0, max: 10000, step: 0.5, unit: "$/TB/mo" },
    hardwareCost: { param: "hw", label: "Upfront hardware purchase", group: "hardware", min: 0, max: 10000000, step: 100, unit: "$" },
    depreciationYears: { param: "dy", label: "Depreciation period", group: "hardware", min: 1, max: 20, step: 1, unit: "yrs" },
    hostingMonthly: { param: "ho", label: "Hosting / colocation / electricity", group: "ongoing", min: 0, max: 100000, step: 5, unit: "$/mo" },
    bandwidthMonthly: { param: "bw", label: "Internet bandwidth & CDN", group: "ongoing", min: 0, max: 100000, step: 5, unit: "$/mo" },
    backupsMonthly: { param: "bk", label: "Off-site backups", group: "ongoing", min: 0, max: 100000, step: 5, unit: "$/mo" },
    adminHoursPerMonth: { param: "ah", label: "Admin hours per month", group: "admin", min: 0, max: 1000, step: 0.5, unit: "hrs/mo" },
    adminHourlyRate: { param: "ar", label: "Hourly labor rate", group: "admin", min: 0, max: 1000, step: 1, unit: "$/hr" },
    retainedMonthly: { param: "rt", label: "Retained commercial tools", group: "retained", min: 0, max: 50000, step: 1, unit: "$/mo" }
  };

  var FIELD_KEYS = Object.keys(FIELD_SPECS);
  var PARAM_TO_FIELD = {};
  FIELD_KEYS.forEach(function (k) {
    PARAM_TO_FIELD[FIELD_SPECS[k].param] = k;
  });

  var SCENARIOS = {
    existing: {
      id: "existing",
      label: "Existing hardware",
      shortLabel: "Existing hardware",
      audience: "PEG station, municipality, school, homelab",
      description: "Runs on an existing server, workstation, or NAS you already own. Benchmarks published annual business-tier commercial plans (Dec 2026) against $0 new hardware, real Backblaze B2 off-site backups ($6.95/TB/mo), BunnyCDN delivery, electricity, and paid IT upkeep.",
      defaults: {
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
      }
    },
    purchased: {
      id: "purchased",
      label: "Purchased hardware",
      shortLabel: "Purchased hardware",
      audience: "Production company, nonprofit, institution",
      description: "Buys a dedicated mini-server and dual 16 TB enterprise NAS drives in RAID-1 upfront ($2,200 depreciated over 4 years), benchmarked against published Dec 2026 business-tier commercial plans with real Backblaze B2 off-site backups, BunnyCDN delivery, electricity, and paid IT upkeep.",
      defaults: {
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
      }
    },
    cloud: {
      id: "cloud",
      label: "Cloud hosting",
      shortLabel: "Cloud hosting",
      audience: "Independent creator, distributed organization",
      description: "Rents an 8 GB cloud VPS (e.g., Hetzner), Backblaze B2 object storage & off-site backups ($6.95/TB/mo), and BunnyCDN delivery with $0 upfront hardware, benchmarked against published Dec 2026 pro/individual commercial plans. Zero out tools you don't pay for to see when commercial SaaS costs less.",
      defaults: {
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
    }
  };

  var SCENARIO_IDS = ["existing", "purchased", "cloud"];
  var DEFAULT_SCENARIO = "existing";
  var STRICT_NONNEG_NUM_RE = /^\d+(?:\.\d+)?$/;

  function isValidScenario(id) {
    return typeof id === "string" && SCENARIO_IDS.indexOf(id) !== -1;
  }

  function cloneDefaults(scenarioId) {
    var id = isValidScenario(scenarioId) ? scenarioId : DEFAULT_SCENARIO;
    var src = SCENARIOS[id].defaults;
    var out = {};
    for (var i = 0; i < FIELD_KEYS.length; i++) {
      var k = FIELD_KEYS[i];
      out[k] = src[k];
    }
    return out;
  }

  function roundCents(n) {
    return Math.round((n + Number.EPSILON) * 100) / 100;
  }

  function clampNumber(key, rawValue, fallback) {
    var spec = FIELD_SPECS[key];
    if (!spec) return fallback;
    var n = typeof rawValue === "number" ? rawValue : parseStrictNonNegative(rawValue);
    if (n === null || !Number.isFinite(n)) return fallback;
    if (n < spec.min) return spec.min;
    if (n > spec.max) return spec.max;
    return n;
  }

  function parseStrictNonNegative(raw) {
    if (typeof raw === "number") {
      return Number.isFinite(raw) && raw >= 0 ? raw : null;
    }
    if (typeof raw !== "string") return null;
    var trimmed = raw.trim();
    if (!trimmed || trimmed.length > 16) return null;
    if (!STRICT_NONNEG_NUM_RE.test(trimmed)) return null;
    var num = Number(trimmed);
    return Number.isFinite(num) && num >= 0 ? num : null;
  }

  function sanitizeInputs(rawInputs, scenarioId) {
    var base = cloneDefaults(scenarioId);
    if (!rawInputs || typeof rawInputs !== "object") return base;
    for (var i = 0; i < FIELD_KEYS.length; i++) {
      var k = FIELD_KEYS[i];
      if (Object.prototype.hasOwnProperty.call(rawInputs, k)) {
        base[k] = clampNumber(k, rawInputs[k], base[k]);
      }
    }
    return base;
  }

  /**
   * Core calculation engine.
   *
   * Compound annual storage growth:
   *   For 1-indexed year y (1..5): storageTb(y) = storageTb * (1 + storageGrowthPct/100)^(y-1)
   *   Monthly storage cost in year y = storageTb(y) * storageCostPerTbMonth
   *
   * Cash-flow self-hosted cost:
   *   Month 0 upfront hardwareCost + monthly operating costs (hosting + bandwidth + backups + storage + admin + retained).
   *
   * Amortized (depreciated) hardware accounting:
   *   hardwareMonthlyDepreciation = hardwareCost / (depreciationYears * 12), applied for months 1..(depreciationYears * 12).
   *   After depreciation ends, amortized cumulative total equals cash-flow cumulative total.
   */
  function calculate(rawInputs, scenarioId, options) {
    var id = isValidScenario(scenarioId) ? scenarioId : DEFAULT_SCENARIO;
    var inputs = sanitizeInputs(rawInputs, id);
    var startDate = options && options.startDate instanceof Date && !Number.isNaN(options.startDate.getTime())
      ? new Date(options.startDate.getTime())
      : new Date();

    var commercialMonthly =
      inputs.commVideoHosting +
      inputs.commLiveStudio +
      inputs.commReview +
      inputs.commWebinars +
      inputs.commMultistream +
      inputs.commOther;

    var adminMonthly = inputs.adminHoursPerMonth * inputs.adminHourlyRate;
    var fixedOngoingMonthly =
      inputs.hostingMonthly +
      inputs.bandwidthMonthly +
      inputs.backupsMonthly +
      adminMonthly +
      inputs.retainedMonthly;

    var depreciationMonths = Math.max(12, Math.round(inputs.depreciationYears * 12));
    var hardwareMonthlyDepreciation = inputs.hardwareCost / depreciationMonths;
    var hardwareAnnualDepreciation = inputs.hardwareCost / inputs.depreciationYears;

    var growthFactor = 1 + inputs.storageGrowthPct / 100;

    var monthly = [];
    var yearly = [];
    var commCum = 0;
    var selfCashCum = inputs.hardwareCost;
    var selfAmortCum = 0;
    var breakEvenMonth = null;

    for (var y = 0; y < HORIZON_YEARS; y++) {
      var yearStorageTb = inputs.storageTb * Math.pow(growthFactor, y);
      var yearStorageMonthly = yearStorageTb * inputs.storageCostPerTbMonth;
      var yearOpMonthly = fixedOngoingMonthly + yearStorageMonthly;

      var yearComm = 0;
      var yearOp = 0;
      var yearStorage = 0;
      var yearHardwareDep = 0;

      for (var moInYear = 1; moInYear <= 12; moInYear++) {
        var m = y * 12 + moInYear;
        var monthDep = m <= depreciationMonths ? hardwareMonthlyDepreciation : 0;

        commCum += commercialMonthly;
        selfCashCum += yearOpMonthly;
        selfAmortCum += yearOpMonthly + monthDep;

        yearComm += commercialMonthly;
        yearOp += yearOpMonthly;
        yearStorage += yearStorageMonthly;
        yearHardwareDep += monthDep;

        if (breakEvenMonth === null && selfCashCum <= commCum) {
          if (!(inputs.hardwareCost === 0 && commercialMonthly === 0 && yearOpMonthly === 0)) {
            breakEvenMonth = m;
          }
        }

        monthly.push({
          month: m,
          year: y + 1,
          storageTb: yearStorageTb,
          commercialMonthly: roundCents(commercialMonthly),
          selfHostedOperatingMonthly: roundCents(yearOpMonthly),
          hardwareDepreciationMonthly: roundCents(monthDep),
          commercialCumulative: roundCents(commCum),
          selfHostedCashCumulative: roundCents(selfCashCum),
          selfHostedAmortizedCumulative: roundCents(selfAmortCum),
          netCashSavings: roundCents(commCum - selfCashCum),
          netAmortizedSavings: roundCents(commCum - selfAmortCum)
        });
      }

      var yearHardwareCash = y === 0 ? inputs.hardwareCost : 0;
      yearly.push({
        year: y + 1,
        storageTb: roundCents(yearStorageTb),
        storageCostAnnual: roundCents(yearStorage),
        storageCostMonthly: roundCents(yearStorageMonthly),
        commercialAnnual: roundCents(yearComm),
        selfHostedOperatingAnnual: roundCents(yearOp),
        hardwareCashOutlay: roundCents(yearHardwareCash),
        hardwareDepreciationAnnual: roundCents(yearHardwareDep),
        selfHostedCashAnnual: roundCents(yearHardwareCash + yearOp),
        selfHostedAmortizedAnnual: roundCents(yearHardwareDep + yearOp),
        commercialCumulative: roundCents(commCum),
        selfHostedCashCumulative: roundCents(selfCashCum),
        selfHostedAmortizedCumulative: roundCents(selfAmortCum),
        netCashSavings: roundCents(commCum - selfCashCum),
        netAmortizedSavings: roundCents(commCum - selfAmortCum)
      });
    }

    var y1 = yearly[0];
    var y3 = yearly[2];
    var y5 = yearly[4];

    var totals = {
      year1: {
        commercial: y1.commercialCumulative,
        selfHosted: y1.selfHostedCashCumulative,
        selfHostedAmortized: y1.selfHostedAmortizedCumulative,
        savings: y1.netCashSavings,
        savingsAmortized: y1.netAmortizedSavings
      },
      year3: {
        commercial: y3.commercialCumulative,
        selfHosted: y3.selfHostedCashCumulative,
        selfHostedAmortized: y3.selfHostedAmortizedCumulative,
        savings: y3.netCashSavings,
        savingsAmortized: y3.netAmortizedSavings
      },
      year5: {
        commercial: y5.commercialCumulative,
        selfHosted: y5.selfHostedCashCumulative,
        selfHostedAmortized: y5.selfHostedAmortizedCumulative,
        savings: y5.netCashSavings,
        savingsAmortized: y5.netAmortizedSavings
      }
    };

    var bothZero = commercialMonthly === 0 && inputs.hardwareCost === 0 && fixedOngoingMonthly === 0 && inputs.storageCostPerTbMonth * inputs.storageTb === 0;
    var verdict;
    var verdictHeadline;
    var verdictBody;

    if (bothZero || (totals.year5.savings === 0 && totals.year3.savings === 0)) {
      verdict = "even";
      verdictHeadline = "Estimated 5-year costs are identical";
      verdictBody = "Based on your inputs, commercial services and self-hosting CuePorch cost the same over 5 years. Self-hosting still gives you ownership, privacy, and zero platform lock-in.";
    } else if (totals.year5.savings < 0) {
      verdict = "commercial_cheaper";
      verdictHeadline = "Commercial services are estimated to cost less";
      verdictBody = "Based on your inputs, staying with commercial services is estimated to cost less over 3–5 years. Self-hosting CuePorch still gives you ownership and independence, but it won't save money at this scale.";
    } else {
      verdict = "self_hosted_cheaper";
      if (totals.year3.savings < 0) {
        verdictHeadline = "Self-hosting breaks even after Year 3";
        verdictBody = "Upfront hardware keeps self-hosting higher through Year 3, then CuePorch pulls ahead with estimated net savings of " + formatCurrency(totals.year5.savings) + " by Year 5.";
      } else {
        verdictHeadline = "Self-hosting CuePorch is estimated to save money";
        verdictBody = "Based on your inputs, self-hosting CuePorch saves an estimated " + formatCurrency(totals.year3.savings) + " over 3 years and " + formatCurrency(totals.year5.savings) + " over 5 years, including your entered labor, backups, and storage growth.";
      }
    }

    var y3Verdict = totals.year3.savings < 0
      ? "commercial_cheaper"
      : totals.year3.savings > 0
        ? "self_hosted_cheaper"
        : "even";

    var breakEvenDate = null;
    var breakEvenLabel = "Does not break even within 5 years";
    if (breakEvenMonth !== null) {
      breakEvenDate = new Date(Date.UTC(startDate.getUTCFullYear(), startDate.getUTCMonth() + breakEvenMonth, 1));
      var monthName = breakEvenDate.toLocaleString("en-US", { month: "short", year: "numeric", timeZone: "UTC" });
      if (breakEvenMonth === 1) {
        breakEvenLabel = "Month 1 (immediate — " + monthName + ")";
      } else {
        breakEvenLabel = "Month " + breakEvenMonth + " (~" + monthName + ")";
      }
      if (totals.year5.savings < 0) {
        breakEvenLabel = "Crossed at Month " + breakEvenMonth + ", then storage growth exceeds commercial by Year 5";
      }
    } else if (bothZero) {
      breakEvenLabel = "Even from Month 1 ($0 vs $0)";
    }

    var remainingBookValueYear3 = Math.max(0, inputs.hardwareCost - hardwareMonthlyDepreciation * Math.min(36, depreciationMonths));
    var remainingBookValueYear5 = Math.max(0, inputs.hardwareCost - hardwareMonthlyDepreciation * Math.min(60, depreciationMonths));

    return {
      scenario: id,
      inputs: inputs,
      monthlySummary: {
        commercialMonthly: roundCents(commercialMonthly),
        adminMonthly: roundCents(adminMonthly),
        year1StorageMonthly: roundCents(inputs.storageTb * inputs.storageCostPerTbMonth),
        year1OperatingMonthly: roundCents(fixedOngoingMonthly + inputs.storageTb * inputs.storageCostPerTbMonth),
        hardwareAnnualDepreciation: roundCents(hardwareAnnualDepreciation),
        hardwareMonthlyDepreciation: roundCents(hardwareMonthlyDepreciation),
        year1AmortizedMonthly: roundCents(fixedOngoingMonthly + inputs.storageTb * inputs.storageCostPerTbMonth + hardwareMonthlyDepreciation)
      },
      hardware: {
        upfrontCost: roundCents(inputs.hardwareCost),
        depreciationYears: inputs.depreciationYears,
        depreciationMonths: depreciationMonths,
        annualDepreciation: roundCents(hardwareAnnualDepreciation),
        monthlyDepreciation: roundCents(hardwareMonthlyDepreciation),
        remainingBookValueYear3: roundCents(remainingBookValueYear3),
        remainingBookValueYear5: roundCents(remainingBookValueYear5)
      },
      totals: totals,
      yearly: yearly,
      monthly: monthly,
      breakEvenMonth: breakEvenMonth,
      breakEvenDate: breakEvenDate ? breakEvenDate.toISOString().slice(0, 7) : null,
      breakEvenLabel: breakEvenLabel,
      verdict: verdict,
      y3Verdict: y3Verdict,
      verdictHeadline: verdictHeadline,
      verdictBody: verdictBody
    };
  }

  function toQueryString(scenarioId, rawInputs) {
    var id = isValidScenario(scenarioId) ? scenarioId : DEFAULT_SCENARIO;
    var inputs = sanitizeInputs(rawInputs, id);
    var params = new URLSearchParams();
    params.set("s", id);
    for (var i = 0; i < FIELD_KEYS.length; i++) {
      var k = FIELD_KEYS[i];
      var val = inputs[k];
      params.set(FIELD_SPECS[k].param, String(val));
    }
    return params.toString();
  }

  function parseParams(search) {
    var str = typeof search === "string" ? search : "";
    if (str.charAt(0) === "?") str = str.slice(1);
    var params = new URLSearchParams(str);
    var rejectedKeys = [];

    var rawScenario = params.get("s");
    var scenario = DEFAULT_SCENARIO;
    if (rawScenario !== null) {
      if (isValidScenario(rawScenario)) {
        scenario = rawScenario;
      } else {
        rejectedKeys.push("s");
      }
    }

    var inputs = cloneDefaults(scenario);
    params.forEach(function (rawVal, key) {
      if (key === "s") return;
      if (!Object.prototype.hasOwnProperty.call(PARAM_TO_FIELD, key)) {
        rejectedKeys.push(key);
        return;
      }
      var fieldKey = PARAM_TO_FIELD[key];
      var spec = FIELD_SPECS[fieldKey];
      var parsed = parseStrictNonNegative(rawVal);
      if (parsed === null || parsed < spec.min || parsed > spec.max) {
        rejectedKeys.push(key);
        return;
      }
      inputs[fieldKey] = parsed;
    });

    return {
      scenario: scenario,
      inputs: inputs,
      rejectedKeys: rejectedKeys
    };
  }

  function formatCurrency(value, options) {
    var n = Number.isFinite(value) ? value : 0;
    var showSign = options && options.showSign;
    var abs = Math.abs(n);
    var formatted = abs.toLocaleString("en-US", {
      style: "currency",
      currency: "USD",
      maximumFractionDigits: abs % 1 === 0 ? 0 : 2
    });
    if (n < 0) return "-" + formatted;
    if (showSign && n > 0) return "+" + formatted;
    return formatted;
  }

  function formatSavingsLabel(value) {
    if (value > 0) return formatCurrency(value) + " saved";
    if (value < 0) return formatCurrency(Math.abs(value)) + " more to self-host";
    return "$0 difference";
  }

  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) {
        if (k === "className") node.className = attrs[k];
        else if (k === "textContent") node.textContent = attrs[k];
        else if (k.indexOf("on") === 0 && typeof attrs[k] === "function") {
          node.addEventListener(k.slice(2).toLowerCase(), attrs[k]);
        } else {
          node.setAttribute(k, attrs[k]);
        }
      });
    }
    if (children) {
      for (var i = 0; i < children.length; i++) {
        var child = children[i];
        if (child === null || child === undefined || child === false) continue;
        node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
      }
    }
    return node;
  }

  function mount(container) {
    if (!container || typeof document === "undefined") return null;

    var mode = container.getAttribute("data-calculator-mode") === "compact" ? "compact" : "full";
    var syncUrl = mode === "full" && container.getAttribute("data-sync-url") !== "false";
    var fullPageHref = container.getAttribute("data-costs-href") || "costs/";

    var initial = mode === "full" && typeof window !== "undefined"
      ? parseParams(window.location.search)
      : { scenario: DEFAULT_SCENARIO, inputs: cloneDefaults(DEFAULT_SCENARIO), rejectedKeys: [] };

    var state = {
      scenario: initial.scenario,
      inputs: initial.inputs
    };

    var inputEls = {};
    var scenarioBtns = {};
    var statusRegion;
    var summaryRefs = {};

    function updateUrl() {
      if (!syncUrl || typeof window === "undefined" || !window.history || !window.history.replaceState) return;
      var qs = toQueryString(state.scenario, state.inputs);
      var newUrl = window.location.pathname + "?" + qs + window.location.hash;
      window.history.replaceState(null, "", newUrl);
    }

    function setScenario(id) {
      if (!isValidScenario(id)) return;
      state.scenario = id;
      state.inputs = cloneDefaults(id);
      Object.keys(scenarioBtns).forEach(function (key) {
        var active = key === id;
        scenarioBtns[key].classList.toggle("is-active", active);
        scenarioBtns[key].setAttribute("aria-pressed", active ? "true" : "false");
      });
      FIELD_KEYS.forEach(function (k) {
        if (inputEls[k]) inputEls[k].value = String(state.inputs[k]);
      });
      if (summaryRefs.scenarioDesc) {
        summaryRefs.scenarioDesc.textContent = SCENARIOS[id].description;
      }
      if (summaryRefs.scenarioAudience) {
        summaryRefs.scenarioAudience.textContent = SCENARIOS[id].audience;
      }
      renderResults();
      updateUrl();
    }

    function handleFieldInput(fieldKey, rawValue) {
      var spec = FIELD_SPECS[fieldKey];
      var parsed = parseStrictNonNegative(rawValue);
      if (parsed === null) {
        state.inputs[fieldKey] = spec.min;
      } else {
        state.inputs[fieldKey] = Math.min(spec.max, Math.max(spec.min, parsed));
      }
      renderResults();
      updateUrl();
    }

    function makeField(fieldKey) {
      var spec = FIELD_SPECS[fieldKey];
      var id = "cp-calc-" + mode + "-" + spec.param;
      var input = el("input", {
        type: "number",
        id: id,
        name: spec.param,
        className: "calc-input",
        min: String(spec.min),
        max: String(spec.max),
        step: String(spec.step),
        inputmode: "decimal",
        value: String(state.inputs[fieldKey]),
        "aria-label": spec.label + " (" + spec.unit + ")"
      });
      input.addEventListener("input", function () {
        handleFieldInput(fieldKey, input.value);
      });
      input.addEventListener("blur", function () {
        input.value = String(state.inputs[fieldKey]);
      });
      inputEls[fieldKey] = input;

      return el("label", { className: "calc-field", for: id }, [
        el("span", { className: "calc-field-label", textContent: spec.label }),
        el("span", { className: "calc-input-wrap" }, [
          input,
          el("span", { className: "calc-unit", textContent: spec.unit })
        ])
      ]);
    }

    function makeGroup(title, subtitle, keys) {
      return el("fieldset", { className: "calc-group" }, [
        el("legend", { className: "calc-group-title", textContent: title }),
        subtitle ? el("p", { className: "calc-group-sub", textContent: subtitle }) : null,
        el("div", { className: "calc-fields-grid" }, keys.map(makeField))
      ]);
    }

    function renderBarChart(res) {
      var maxVal = 1;
      for (var i = 0; i < res.yearly.length; i++) {
        var row = res.yearly[i];
        if (row.commercialCumulative > maxVal) maxVal = row.commercialCumulative;
        if (row.selfHostedCashCumulative > maxVal) maxVal = row.selfHostedCashCumulative;
      }

      var host = summaryRefs.chart;
      if (!host) return;
      host.textContent = "";

      for (var j = 0; j < res.yearly.length; j++) {
        var y = res.yearly[j];
        var commPct = Math.max(0, Math.min(100, (y.commercialCumulative / maxVal) * 100));
        var selfPct = Math.max(0, Math.min(100, (y.selfHostedCashCumulative / maxVal) * 100));
        var isCheaper = y.netCashSavings >= 0;

        host.appendChild(
          el("div", { className: "calc-chart-row" }, [
            el("div", { className: "calc-chart-yr", textContent: "Year " + y.year }),
            el("div", { className: "calc-chart-bars" }, [
              el("div", { className: "calc-bar-track" }, [
                el("div", {
                  className: "calc-bar-fill calc-bar-comm",
                  style: "width:" + commPct.toFixed(1) + "%"
                }),
                el("span", { className: "calc-bar-val", textContent: formatCurrency(y.commercialCumulative) })
              ]),
              el("div", { className: "calc-bar-track" }, [
                el("div", {
                  className: "calc-bar-fill " + (isCheaper ? "calc-bar-self-win" : "calc-bar-self-warn"),
                  style: "width:" + selfPct.toFixed(1) + "%"
                }),
                el("span", { className: "calc-bar-val", textContent: formatCurrency(y.selfHostedCashCumulative) })
              ])
            ])
          ])
        );
      }
    }

    function renderYearTable(res) {
      var tbody = summaryRefs.tableBody;
      if (!tbody) return;
      tbody.textContent = "";

      for (var i = 0; i < res.yearly.length; i++) {
        var r = res.yearly[i];
        var diffClass = r.netCashSavings > 0 ? "is-pos" : r.netCashSavings < 0 ? "is-neg" : "is-even";
        tbody.appendChild(
          el("tr", null, [
            el("th", { scope: "row", textContent: "Year " + r.year }),
            el("td", { textContent: r.storageTb.toFixed(1) + " TB" }),
            el("td", { textContent: formatCurrency(r.commercialAnnual) }),
            el("td", { textContent: formatCurrency(r.selfHostedOperatingAnnual) }),
            el("td", { textContent: formatCurrency(r.hardwareCashOutlay) }),
            el("td", { textContent: formatCurrency(r.hardwareDepreciationAnnual) }),
            el("td", { textContent: formatCurrency(r.commercialCumulative) }),
            el("td", { textContent: formatCurrency(r.selfHostedCashCumulative) }),
            el("td", { className: "calc-diff-cell " + diffClass, textContent: formatCurrency(r.netCashSavings, { showSign: true }) })
          ])
        );
      }
    }

    function renderResults() {
      var res = calculate(state.inputs, state.scenario);

      var banner = summaryRefs.verdictBanner;
      if (banner) {
        banner.className = "calc-verdict calc-verdict-" + res.verdict;
        summaryRefs.verdictTag.textContent =
          res.verdict === "commercial_cheaper"
            ? "Honest estimate: commercial costs less"
            : res.verdict === "even"
              ? "Break-even estimate"
              : "Estimated savings with CuePorch";
        summaryRefs.verdictHeadline.textContent = res.verdictHeadline;
        summaryRefs.verdictBody.textContent = res.verdictBody;
      }

      if (summaryRefs.breakEven) {
        summaryRefs.breakEven.textContent = res.breakEvenLabel;
      }
      if (summaryRefs.commMonthly) {
        summaryRefs.commMonthly.textContent = formatCurrency(res.monthlySummary.commercialMonthly) + "/mo";
      }
      if (summaryRefs.selfMonthly) {
        summaryRefs.selfMonthly.textContent = formatCurrency(res.monthlySummary.year1OperatingMonthly) + "/mo";
      }
      if (summaryRefs.depNote) {
        if (res.hardware.upfrontCost > 0) {
          summaryRefs.depNote.textContent =
            "Hardware: " + formatCurrency(res.hardware.upfrontCost) +
            " upfront, amortized at " + formatCurrency(res.hardware.monthlyDepreciation) +
            "/mo (" + formatCurrency(res.hardware.annualDepreciation) + "/yr over " +
            res.hardware.depreciationYears + " yrs).";
        } else {
          summaryRefs.depNote.textContent = "Hardware: $0 upfront purchase (using existing hardware or cloud rental).";
        }
      }

      ["year1", "year3", "year5"].forEach(function (horizon) {
        var card = summaryRefs[horizon];
        if (!card) return;
        var t = res.totals[horizon];
        card.comm.textContent = formatCurrency(t.commercial);
        card.self.textContent = formatCurrency(t.selfHosted);
        card.savings.textContent = formatSavingsLabel(t.savings);
        card.savings.className = "calc-horizon-delta " + (t.savings > 0 ? "is-pos" : t.savings < 0 ? "is-neg" : "is-even");
        if (card.amort) {
          card.amort.textContent = res.hardware.upfrontCost > 0 && t.selfHostedAmortized !== t.selfHosted
            ? "Amortized basis: " + formatCurrency(t.selfHostedAmortized)
            : "Cash & amortized equal";
        }
      });

      renderBarChart(res);
      renderYearTable(res);

      if (summaryRefs.openFullLink) {
        var sep = fullPageHref.indexOf("?") === -1 ? "?" : "&";
        summaryRefs.openFullLink.setAttribute("href", fullPageHref + sep + toQueryString(state.scenario, state.inputs));
      }
    }

    container.textContent = "";
    container.classList.add("cp-calc", mode === "compact" ? "cp-calc-compact" : "cp-calc-full");

    // Scenario tabs
    var scenarioBar = el("div", { className: "calc-scenarios", role: "group", "aria-label": "Deployment scenario" });
    SCENARIO_IDS.forEach(function (id) {
      var sc = SCENARIOS[id];
      var btn = el("button", {
        type: "button",
        className: "calc-scenario-btn" + (state.scenario === id ? " is-active" : ""),
        "aria-pressed": state.scenario === id ? "true" : "false",
        "data-scenario": id
      }, [
        el("span", { className: "calc-scenario-title", textContent: sc.label }),
        el("span", { className: "calc-scenario-aud", textContent: sc.audience })
      ]);
      btn.addEventListener("click", function () { setScenario(id); });
      scenarioBtns[id] = btn;
      scenarioBar.appendChild(btn);
    });

    var descBar = el("div", { className: "calc-scenario-meta" }, [
      el("span", { className: "calc-badge-benchmark", textContent: "Published Dec 2026 benchmarks" }),
      summaryRefs.scenarioDesc = el("p", { className: "calc-scenario-desc", textContent: SCENARIOS[state.scenario].description })
    ]);

    // Horizon cards helper
    function makeHorizonCard(key, label) {
      var comm = el("strong", { className: "calc-metric-val" });
      var self = el("strong", { className: "calc-metric-val" });
      var savings = el("div", { className: "calc-horizon-delta" });
      var amort = mode === "full" ? el("div", { className: "calc-horizon-note" }) : null;
      summaryRefs[key] = { comm: comm, self: self, savings: savings, amort: amort };
      return el("div", { className: "calc-horizon-card" }, [
        el("div", { className: "calc-horizon-label", textContent: label }),
        el("div", { className: "calc-horizon-row" }, [
          el("span", { className: "calc-metric-lbl", textContent: "Commercial" }),
          comm
        ]),
        el("div", { className: "calc-horizon-row" }, [
          el("span", { className: "calc-metric-lbl", textContent: "Self-hosted" }),
          self
        ]),
        savings,
        amort
      ]);
    }

    var verdictBanner = el("div", { className: "calc-verdict", role: "status", "aria-live": "polite" }, [
      summaryRefs.verdictTag = el("span", { className: "calc-verdict-tag" }),
      summaryRefs.verdictHeadline = el("h3", { className: "calc-verdict-headline" }),
      summaryRefs.verdictBody = el("p", { className: "calc-verdict-body" })
    ]);
    summaryRefs.verdictBanner = verdictBanner;

    var chartLegend = el("div", { className: "calc-chart-legend" }, [
      el("span", { className: "calc-legend-item" }, [el("span", { className: "calc-swatch calc-swatch-comm" }), "Commercial cumulative"]),
      el("span", { className: "calc-legend-item" }, [el("span", { className: "calc-swatch calc-swatch-win" }), "CuePorch (saves money)"]),
      el("span", { className: "calc-legend-item" }, [el("span", { className: "calc-swatch calc-swatch-warn" }), "CuePorch (costs more)"])
    ]);

    summaryRefs.chart = el("div", { className: "calc-chart", "aria-label": "5-year cumulative cost comparison" });

    var inputsColumn;
    if (mode === "compact") {
      inputsColumn = el("div", { className: "calc-inputs-compact" }, [
        makeGroup("Commercial subscriptions", "Current monthly SaaS spend (Dec 2026 benchmark defaults).", [
          "commVideoHosting", "commLiveStudio", "commReview", "commWebinars"
        ]),
        makeGroup("Storage, hardware & admin", "Include realistic labor time and storage growth.", [
          "storageTb", "storageGrowthPct", "storageCostPerTbMonth", "hardwareCost",
          "hostingMonthly", "backupsMonthly", "adminHoursPerMonth", "adminHourlyRate"
        ])
      ]);
    } else {
      var actions = el("div", { className: "calc-actions" }, [
        el("button", {
          type: "button",
          className: "calc-btn calc-btn-primary",
          textContent: "Copy shareable link",
          onclick: function () {
            var url = window.location.origin + window.location.pathname + "?" + toQueryString(state.scenario, state.inputs);
            if (navigator.clipboard && navigator.clipboard.writeText) {
              navigator.clipboard.writeText(url).then(function () {
                statusRegion.textContent = "Shareable link copied to clipboard.";
              }, function () {
                statusRegion.textContent = "Could not access clipboard. Copy the URL from your browser address bar.";
              });
            } else {
              statusRegion.textContent = "Copy the URL from your browser address bar to share this scenario.";
            }
          }
        }),
        el("button", {
          type: "button",
          className: "calc-btn calc-btn-secondary",
          textContent: "Reset defaults",
          onclick: function () {
            setScenario(state.scenario);
            statusRegion.textContent = "Reset to December 2026 benchmark defaults for " + SCENARIOS[state.scenario].label + ".";
          }
        }),
        statusRegion = el("span", { className: "calc-action-status", role: "status", "aria-live": "polite" })
      ]);

      inputsColumn = el("div", { className: "calc-inputs-col" }, [
        actions,
        makeGroup("1. Current commercial subscriptions", "Monthly spend on the tools you expect to replace (Dec 2026 published benchmark defaults — edit to match your invoices).", [
          "commVideoHosting", "commLiveStudio", "commReview", "commWebinars", "commMultistream", "commOther"
        ]),
        makeGroup("2. Storage & annual growth", "Compound annual storage growth applied each year (Year 1 = starting TB).", [
          "storageTb", "storageGrowthPct", "storageCostPerTbMonth"
        ]),
        makeGroup("3. Hardware & depreciation", "Upfront purchase hits cash flow in Year 1; amortized cost spreads evenly over depreciation years.", [
          "hardwareCost", "depreciationYears"
        ]),
        makeGroup("4. Ongoing self-hosting costs", "Monthly recurring infrastructure bills.", [
          "hostingMonthly", "bandwidthMonthly", "backupsMonthly"
        ]),
        makeGroup("5. Administration labor", "Value your own or staff maintenance time honestly.", [
          "adminHoursPerMonth", "adminHourlyRate"
        ]),
        makeGroup("6. Retained commercial subscriptions", "Any paid services you plan to keep running alongside CuePorch.", [
          "retainedMonthly"
        ])
      ]);
    }

    var resultsColumn = el("div", { className: "calc-results-col" }, [
      verdictBanner,
      el("div", { className: "calc-meta-strip" }, [
        el("div", { className: "calc-meta-item" }, [
          el("span", { className: "calc-meta-lbl", textContent: "Estimated break-even" }),
          summaryRefs.breakEven = el("strong", { className: "calc-meta-val" })
        ]),
        el("div", { className: "calc-meta-item" }, [
          el("span", { className: "calc-meta-lbl", textContent: "Commercial / mo" }),
          summaryRefs.commMonthly = el("strong", { className: "calc-meta-val" })
        ]),
        el("div", { className: "calc-meta-item" }, [
          el("span", { className: "calc-meta-lbl", textContent: "Self-hosted OpEx (Yr 1)" }),
          summaryRefs.selfMonthly = el("strong", { className: "calc-meta-val" })
        ])
      ]),
      summaryRefs.depNote = el("p", { className: "calc-dep-note" }),
      el("div", { className: "calc-horizons" }, [
        makeHorizonCard("year1", "1-Year Total"),
        makeHorizonCard("year3", "3-Year Total"),
        makeHorizonCard("year5", "5-Year Total")
      ]),
      el("div", { className: "calc-chart-card" }, [
        el("h4", { className: "calc-subhead", textContent: "Cumulative 5-Year Cash Outlay" }),
        chartLegend,
        summaryRefs.chart
      ])
    ]);

    if (mode === "compact") {
      summaryRefs.openFullLink = el("a", {
        className: "calc-full-link",
        href: fullPageHref,
        textContent: "Open full 5-year calculator & shareable link \u2192"
      });
      resultsColumn.appendChild(summaryRefs.openFullLink);
    }

    container.appendChild(scenarioBar);
    container.appendChild(descBar);
    container.appendChild(el("div", { className: "calc-layout" }, [inputsColumn, resultsColumn]));

    if (mode === "full") {
      var tbody = el("tbody");
      summaryRefs.tableBody = tbody;
      container.appendChild(
        el("div", { className: "calc-table-card" }, [
          el("h4", { className: "calc-subhead", textContent: "Year-by-Year Cost Breakdown (Cash Flow & Depreciation)" }),
          el("div", { className: "calc-table-scroll", tabindex: "0", role: "region", "aria-label": "Year-by-year cost breakdown table" }, [
            el("table", { className: "calc-table" }, [
              el("thead", null, [
                el("tr", null, [
                  el("th", { scope: "col", textContent: "Year" }),
                  el("th", { scope: "col", textContent: "Storage" }),
                  el("th", { scope: "col", textContent: "Commercial / yr" }),
                  el("th", { scope: "col", textContent: "Self-Hosted OpEx" }),
                  el("th", { scope: "col", textContent: "Hardware Cash" }),
                  el("th", { scope: "col", textContent: "Depreciation" }),
                  el("th", { scope: "col", textContent: "Comm. Cumul." }),
                  el("th", { scope: "col", textContent: "Self-Hosted Cumul." }),
                  el("th", { scope: "col", textContent: "Net Diff." })
                ])
              ]),
              tbody
            ])
          ])
        ])
      );
    }

    renderResults();
    if (syncUrl && initial.rejectedKeys.length === 0) {
      updateUrl();
    }

    return {
      getState: function () {
        return { scenario: state.scenario, inputs: Object.assign({}, state.inputs) };
      },
      setScenario: setScenario,
      recalculate: renderResults
    };
  }

  function autoInit() {
    if (typeof document === "undefined") return;
    var nodes = document.querySelectorAll("[data-cueporch-calculator]");
    for (var i = 0; i < nodes.length; i++) {
      if (!nodes[i].__cueporchCalcMounted) {
        nodes[i].__cueporchCalcMounted = true;
        mount(nodes[i]);
      }
    }
  }

  if (typeof document !== "undefined") {
    if (document.readyState === "loading") {
      document.addEventListener("DOMContentLoaded", autoInit);
    } else {
      autoInit();
    }
  }

  return {
    HORIZON_YEARS: HORIZON_YEARS,
    HORIZON_MONTHS: HORIZON_MONTHS,
    SCENARIO_IDS: SCENARIO_IDS,
    DEFAULT_SCENARIO: DEFAULT_SCENARIO,
    SCENARIOS: SCENARIOS,
    FIELD_SPECS: FIELD_SPECS,
    FIELD_KEYS: FIELD_KEYS,
    cloneDefaults: cloneDefaults,
    sanitizeInputs: sanitizeInputs,
    calculate: calculate,
    toQueryString: toQueryString,
    parseParams: parseParams,
    formatCurrency: formatCurrency,
    mount: mount,
    autoInit: autoInit
  };
});
