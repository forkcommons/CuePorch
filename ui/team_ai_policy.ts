import {checked, roleLabels, sessionMarker, teamRequest, type Member} from "./team_api.js";

interface Rule { enabled: boolean; administrators: boolean }
interface Term { language: string; source: string; preferred: string }
interface SoftLimits { jobs: number | null; audio_seconds: number | null; tokens: number | null }
interface Settings {
  features: Record<string, Rule>;
  member_restrictions: Record<string, string[]>;
  dictionary: Term[];
  viewer_questions: boolean;
  result_limit: number | null;
  soft_limits: SoftLimits;
}
interface Usage {
  limit: number | null;
  completed: number;
  backends: {backend: string; model: string; completed: number}[];
}
interface UsageLimit { limit: number | null; used: number; remaining: number | null; percent: number | null; status: string }
interface LedgerTotals {
  jobs: number;
  succeeded: number;
  failed: number;
  in_progress: number;
  audio_seconds: number;
  tokens: number;
  duration_seconds: number;
}
interface LedgerBackend extends LedgerTotals {
  backend_kind?: string;
  provider?: string;
  model?: string;
  label: string;
}
interface LedgerFeature extends LedgerTotals {
  feature: string;
  label: string;
  backends: LedgerBackend[];
}
interface LedgerReport {
  totals: LedgerTotals;
  features: LedgerFeature[];
  backends: LedgerBackend[];
  soft_limits: {status: string; items: Record<string, UsageLimit>; warnings: string[]};
  warnings: string[];
}
interface Policy {
  revision: string; settings: Settings; usage: Usage; members: Member[];
  soft_limits?: {warnings: string[]}; warnings?: string[];
}

const access = document.querySelector<HTMLFormElement>("#aiAccess")!;
const key = access.querySelector<HTMLInputElement>("input")!;
const form = document.querySelector<HTMLFormElement>("#aiSettings")!;
const status = document.querySelector<HTMLElement>("#aiStatus")!;
const save = form.querySelector<HTMLButtonElement>("button[type=submit]")!;
const usage = document.querySelector<HTMLButtonElement>("#aiUsage")!;
const resultLimit = document.querySelector<HTMLInputElement>("#aiResultLimit")!;
const usageTotal = document.querySelector<HTMLElement>("#aiUsageTotal")!;
const usageBackends = document.querySelector<HTMLUListElement>("#aiUsageBackends")!;
const dictionary = document.querySelector<HTMLTextAreaElement>("#aiDictionary")!;
const questions = document.querySelector<HTMLInputElement>("#enableViewerQuestions")!;
const softJobs = document.querySelector<HTMLInputElement>("#aiSoftJobs")!;
const softAudioSeconds = document.querySelector<HTMLInputElement>("#aiSoftAudioSeconds")!;
const softTokens = document.querySelector<HTMLInputElement>("#aiSoftTokens")!;
const softWarnings = document.querySelector<HTMLElement>("#aiSoftWarnings")!;
const ledger = document.querySelector<HTMLElement>("#aiLedger")!;
const ledgerRange = document.querySelector<HTMLSelectElement>("#aiLedgerRange")!;
const ledgerFeature = document.querySelector<HTMLSelectElement>("#aiLedgerFeature")!;
const ledgerBackend = document.querySelector<HTMLSelectElement>("#aiLedgerBackend")!;
const ledgerApply = document.querySelector<HTMLButtonElement>("#aiLedgerApply")!;
const ledgerCsv = document.querySelector<HTMLButtonElement>("#aiLedgerCsv")!;
const ledgerWarnings = document.querySelector<HTMLElement>("#aiLedgerWarnings")!;
const ledgerStatus = document.querySelector<HTMLElement>("#aiLedgerStatus")!;
const ledgerSummary = document.querySelector<HTMLElement>("#aiLedgerSummary")!;
const ledgerLimits = document.querySelector<HTMLElement>("#aiLedgerLimits")!;
const ledgerFeatures = document.querySelector<HTMLUListElement>("#aiLedgerFeatures")!;
const ledgerBackends = document.querySelector<HTMLUListElement>("#aiLedgerBackends")!;
const memberPicker = document.querySelector<HTMLSelectElement>("#aiMember")!;
const memberWorkflows = document.querySelector<HTMLFieldSetElement>("#aiMemberWorkflows")!;
const memberChecks = Array.from(memberWorkflows.querySelectorAll<HTMLInputElement>("input"));
const workflows = Array.from(form.querySelectorAll<HTMLFieldSetElement>("[data-feature]"), row => ({
  feature: row.dataset.feature!,
  enabled: row.querySelector<HTMLInputElement>("[name=enabled]")!,
  administrators: row.querySelector<HTMLInputElement>("[name=administrators]")!,
}));
let revision = "";
let credential = sessionStorage.getItem("cueporchOperator") || sessionMarker;
let memberRestrictions: Record<string, string[]> = {};

const aiUsageLimitLabels: Record<string, string> = {
  jobs: "jobs",
  audio_seconds: "audio seconds",
  tokens: "tokens",
};

function formatValue(value: number, digits = 0) {
  return Number.isFinite(value) ? value.toLocaleString(undefined, {maximumFractionDigits: digits}) : "0";
}

function showWarnings(element: HTMLElement, warnings: string[]) {
  element.textContent = warnings.join(" ");
  element.hidden = warnings.length === 0;
}

function breakdownText(row: LedgerTotals) {
  return `${row.jobs} jobs (${row.succeeded} succeeded, ${row.failed} failed) · `
    + `${formatValue(row.audio_seconds, 1)}s audio · ${formatValue(row.tokens)} tokens`;
}

function ledgerListItem(text: string) {
  const item = document.createElement("li");
  item.textContent = text;
  return item;
}

function softLimitValues(): SoftLimits {
  const limit = (input: HTMLInputElement) => input.value.trim() === "" ? null : Number(input.value);
  return {jobs: limit(softJobs), audio_seconds: limit(softAudioSeconds), tokens: limit(softTokens)};
}

function aiUsageFetch(path: string) {
  const headers: Record<string, string> = {};
  if (credential) headers.Authorization = `Bearer ${credential}`;
  return fetch(path, {headers});
}

function ledgerQuery() {
  const params = new URLSearchParams();
  params.set("range", ledgerRange.value);
  if (ledgerFeature.value) params.set("feature", ledgerFeature.value);
  if (ledgerBackend.value) params.set("backend", ledgerBackend.value);
  return params.toString();
}

function renderLedger(report: LedgerReport) {
  showWarnings(ledgerWarnings, report.warnings || report.soft_limits?.warnings || []);
  const totals = report.totals;
  const parts = [`${totals.jobs} AI jobs`, `${totals.succeeded} succeeded`, `${totals.failed} not completed`];
  if (totals.in_progress) parts.push(`${totals.in_progress} in progress`);
  parts.push(`${formatValue(totals.audio_seconds, 1)}s audio`, `${formatValue(totals.tokens)} tokens`,
    `${formatValue(totals.duration_seconds, 1)}s processing`);
  ledgerSummary.textContent = parts.join(" · ");
  const items = report.soft_limits?.items || {};
  const configured = Object.entries(items).filter(([, item]) => item.limit !== null);
  ledgerLimits.textContent = configured.length
    ? "Soft caps (30 days): " + configured.map(([key, item]) =>
      `${aiUsageLimitLabels[key] || key} ${formatValue(item.used, 2)} of ${formatValue(item.limit ?? 0, 2)} `
      + `(${item.status}${item.percent === null ? "" : `, ${item.percent}%`})`).join(" · ")
    : "Soft caps (30 days): none configured.";
  ledgerFeatures.replaceChildren(...(report.features.length ? report.features.map(feature => {
    const backendNote = feature.backends?.length
      ? ` · ${feature.backends.map(backend => `${backend.label} (${backend.jobs})`).join(", ")}`
      : "";
    return ledgerListItem(`${feature.label}: ${breakdownText(feature)}${backendNote}`);
  }) : [ledgerListItem("No AI usage in this range.")]));
  ledgerBackends.replaceChildren(...(report.backends.length ? report.backends.map(backend =>
    ledgerListItem(`${backend.label}: ${breakdownText(backend)}`)) : [ledgerListItem("No AI usage in this range.")]));
}

async function loadLedger() {
  ledgerStatus.textContent = "";
  try {
    const response = await checked(await aiUsageFetch("/api/ai/usage?" + ledgerQuery()));
    renderLedger(await response.json() as LedgerReport);
  } catch (error) {
    ledgerStatus.textContent = error instanceof Error ? error.message : String(error);
  }
}

function showMember() {
  const member = memberPicker.value;
  memberWorkflows.hidden = !member;
  const blocked = memberRestrictions[member] || [];
  for (const box of memberChecks) box.checked = blocked.includes(box.value);
}

memberPicker.onchange = showMember;
memberWorkflows.onchange = () => {
  memberRestrictions[memberPicker.value] = memberChecks.filter(box => box.checked).map(box => box.value);
};

function show(policy: Policy) {
  revision = policy.revision;
  const selected = memberPicker.value;
  memberRestrictions = policy.settings.member_restrictions;
  memberPicker.replaceChildren(new Option("Choose a member", ""), ...policy.members.map(member =>
    new Option(`${member.name} (${member.email}) · ${roleLabels[member.role]}`, member.id)));
  if (policy.members.some(member => member.id === selected)) memberPicker.value = selected;
  showMember();
  for (const row of workflows) {
    const rule = policy.settings.features[row.feature];
    row.enabled.checked = rule.enabled;
    row.administrators.checked = rule.administrators;
  }
  dictionary.value = policy.settings.dictionary.map(({language, source, preferred}) =>
    [language, source, preferred].join("\t")).join("\n");
  questions.checked = policy.settings.viewer_questions;
  const {limit, completed, backends} = policy.usage;
  resultLimit.value = policy.settings.result_limit?.toString() ?? "";
  const softLimits = policy.settings.soft_limits;
  softJobs.value = softLimits.jobs?.toString() ?? "";
  softAudioSeconds.value = softLimits.audio_seconds?.toString() ?? "";
  softTokens.value = softLimits.tokens?.toString() ?? "";
  showWarnings(softWarnings, policy.warnings ?? policy.soft_limits?.warnings ?? []);
  usageTotal.textContent = limit === null
    ? `${completed} completed results in the last 30 days. No workspace limit.`
    : `${completed} of ${limit} results used in the last 30 days. ${Math.max(0, limit - completed)} available.`;
  usageBackends.replaceChildren(...backends.map(row => {
    const item = document.createElement("li");
    const name = [row.backend, row.model].filter(Boolean).join(" · ");
    item.textContent = `${name} · ${row.completed}`;
    return item;
  }));
  usageBackends.hidden = !backends.length;
  access.hidden = true;
  form.hidden = false;
  ledger.hidden = false;
  void loadLedger();
}

function fail(error: unknown) {
  status.textContent = error instanceof Error ? error.message : String(error);
}

async function open() {
  try {
    const response = await checked(await teamRequest("ai", "GET", {}, credential));
    show(await response.json());
    if (credential !== sessionMarker) sessionStorage.setItem("cueporchOperator", credential);
    status.textContent = "";
  } catch (error) {
    fail(error);
  }
}

access.onsubmit = event => {
  event.preventDefault();
  credential = key.value;
  access.reset();
  void open();
};
form.onsubmit = async event => {
  event.preventDefault();
  save.disabled = true;
  try {
    const entries = dictionary.value.split("\n").filter(line => line.trim()).map(line => {
      const columns = line.split("\t").map(value => value.trim());
      if (columns.length !== 3 || columns.some(value => !value)) {
        throw new Error("Use three tab-separated fields on each dictionary line.");
      }
      const [language, source, preferred] = columns;
      return {language, source, preferred};
    });
    const features = Object.fromEntries(workflows.map(row => [
      row.feature, {enabled: row.enabled.checked, administrators: row.administrators.checked},
    ]));
    const response = await checked(await teamRequest("ai", "PUT", {
      revision, settings: {features, dictionary: entries, viewer_questions: questions.checked,
        member_restrictions: memberRestrictions,
        result_limit: resultLimit.value === "" ? null : resultLimit.valueAsNumber,
        soft_limits: softLimitValues()},
    }, credential));
    show(await response.json());
    status.textContent = "AI settings saved.";
  } catch (error) {
    fail(error);
  } finally {
    save.disabled = false;
  }
};

usage.onclick = async () => {
  usage.disabled = true;
  try {
    const response = await checked(await teamRequest("ai/usage", "GET", {}, credential));
    const link = document.createElement("a");
    link.href = URL.createObjectURL(await response.blob());
    link.download = "cueporch-ai-usage.csv";
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  } catch (error) {
    fail(error);
  } finally {
    usage.disabled = false;
  }
};

ledgerApply.onclick = () => void loadLedger();
ledgerCsv.onclick = async () => {
  ledgerStatus.textContent = "";
  ledgerCsv.disabled = true;
  try {
    const response = await checked(await aiUsageFetch("/api/ai/usage.csv?" + ledgerQuery()));
    const link = document.createElement("a");
    link.href = URL.createObjectURL(await response.blob());
    link.download = "cueporch-ai-usage-ledger.csv";
    link.click();
    window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  } catch (error) {
    ledgerStatus.textContent = error instanceof Error ? error.message : String(error);
  } finally {
    ledgerCsv.disabled = false;
  }
};

void open();

document.getElementById("appendVocabulary")!.onclick = () => {
  const fields = ["vocabularyLanguage", "vocabularySource", "vocabularyPreferred"].map(
    id => document.getElementById(id) as HTMLInputElement);
  const values = fields.map(field => field.value.trim());
  if (values.some(value => !value || /[\t\r\n]/.test(value))) {
    status.textContent = "Enter a language, a phrase to replace and a preferred spelling.";
    return;
  }
  dictionary.value = [dictionary.value.trimEnd(), values.join("\t")].filter(Boolean).join("\n");
  fields[1].value = "";
  fields[2].value = "";
  status.textContent = "Phrase added. Save AI settings to use it for new captions.";
};
