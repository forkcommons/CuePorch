import { checked, roleLabels, sessionMarker, teamRequest } from "./team_api.js";
const access = document.querySelector("#aiAccess");
const key = access.querySelector("input");
const form = document.querySelector("#aiSettings");
const status = document.querySelector("#aiStatus");
const save = form.querySelector("button[type=submit]");
const usage = document.querySelector("#aiUsage");
const resultLimit = document.querySelector("#aiResultLimit");
const usageTotal = document.querySelector("#aiUsageTotal");
const usageBackends = document.querySelector("#aiUsageBackends");
const dictionary = document.querySelector("#aiDictionary");
const questions = document.querySelector("#enableViewerQuestions");
const softJobs = document.querySelector("#aiSoftJobs");
const softAudioSeconds = document.querySelector("#aiSoftAudioSeconds");
const softTokens = document.querySelector("#aiSoftTokens");
const softWarnings = document.querySelector("#aiSoftWarnings");
const ledger = document.querySelector("#aiLedger");
const ledgerRange = document.querySelector("#aiLedgerRange");
const ledgerFeature = document.querySelector("#aiLedgerFeature");
const ledgerBackend = document.querySelector("#aiLedgerBackend");
const ledgerApply = document.querySelector("#aiLedgerApply");
const ledgerCsv = document.querySelector("#aiLedgerCsv");
const ledgerWarnings = document.querySelector("#aiLedgerWarnings");
const ledgerStatus = document.querySelector("#aiLedgerStatus");
const ledgerSummary = document.querySelector("#aiLedgerSummary");
const ledgerLimits = document.querySelector("#aiLedgerLimits");
const ledgerFeatures = document.querySelector("#aiLedgerFeatures");
const ledgerBackends = document.querySelector("#aiLedgerBackends");
const memberPicker = document.querySelector("#aiMember");
const memberWorkflows = document.querySelector("#aiMemberWorkflows");
const memberChecks = Array.from(memberWorkflows.querySelectorAll("input"));
const workflows = Array.from(form.querySelectorAll("[data-feature]"), row => ({
    feature: row.dataset.feature,
    enabled: row.querySelector("[name=enabled]"),
    administrators: row.querySelector("[name=administrators]"),
}));
let revision = "";
let credential = sessionStorage.getItem("cueporchOperator") || sessionMarker;
let memberRestrictions = {};
const aiUsageLimitLabels = {
    jobs: "jobs",
    audio_seconds: "audio seconds",
    tokens: "tokens",
};
function formatValue(value, digits = 0) {
    return Number.isFinite(value) ? value.toLocaleString(undefined, { maximumFractionDigits: digits }) : "0";
}
function showWarnings(element, warnings) {
    element.textContent = warnings.join(" ");
    element.hidden = warnings.length === 0;
}
function breakdownText(row) {
    return `${row.jobs} jobs (${row.succeeded} succeeded, ${row.failed} failed) · `
        + `${formatValue(row.audio_seconds, 1)}s audio · ${formatValue(row.tokens)} tokens`;
}
function ledgerListItem(text) {
    const item = document.createElement("li");
    item.textContent = text;
    return item;
}
function softLimitValues() {
    const limit = (input) => input.value.trim() === "" ? null : Number(input.value);
    return { jobs: limit(softJobs), audio_seconds: limit(softAudioSeconds), tokens: limit(softTokens) };
}
function aiUsageFetch(path) {
    const headers = {};
    if (credential)
        headers.Authorization = `Bearer ${credential}`;
    return fetch(path, { headers });
}
function ledgerQuery() {
    const params = new URLSearchParams();
    params.set("range", ledgerRange.value);
    if (ledgerFeature.value)
        params.set("feature", ledgerFeature.value);
    if (ledgerBackend.value)
        params.set("backend", ledgerBackend.value);
    return params.toString();
}
function renderLedger(report) {
    showWarnings(ledgerWarnings, report.warnings || report.soft_limits?.warnings || []);
    const totals = report.totals;
    const parts = [`${totals.jobs} AI jobs`, `${totals.succeeded} succeeded`, `${totals.failed} not completed`];
    if (totals.in_progress)
        parts.push(`${totals.in_progress} in progress`);
    parts.push(`${formatValue(totals.audio_seconds, 1)}s audio`, `${formatValue(totals.tokens)} tokens`, `${formatValue(totals.duration_seconds, 1)}s processing`);
    ledgerSummary.textContent = parts.join(" · ");
    const items = report.soft_limits?.items || {};
    const configured = Object.entries(items).filter(([, item]) => item.limit !== null);
    ledgerLimits.textContent = configured.length
        ? "Soft caps (30 days): " + configured.map(([key, item]) => `${aiUsageLimitLabels[key] || key} ${formatValue(item.used, 2)} of ${formatValue(item.limit ?? 0, 2)} `
            + `(${item.status}${item.percent === null ? "" : `, ${item.percent}%`})`).join(" · ")
        : "Soft caps (30 days): none configured.";
    ledgerFeatures.replaceChildren(...(report.features.length ? report.features.map(feature => {
        const backendNote = feature.backends?.length
            ? ` · ${feature.backends.map(backend => `${backend.label} (${backend.jobs})`).join(", ")}`
            : "";
        return ledgerListItem(`${feature.label}: ${breakdownText(feature)}${backendNote}`);
    }) : [ledgerListItem("No AI usage in this range.")]));
    ledgerBackends.replaceChildren(...(report.backends.length ? report.backends.map(backend => ledgerListItem(`${backend.label}: ${breakdownText(backend)}`)) : [ledgerListItem("No AI usage in this range.")]));
}
async function loadLedger() {
    ledgerStatus.textContent = "";
    try {
        const response = await checked(await aiUsageFetch("/api/ai/usage?" + ledgerQuery()));
        renderLedger(await response.json());
    }
    catch (error) {
        ledgerStatus.textContent = error instanceof Error ? error.message : String(error);
    }
}
function showMember() {
    const member = memberPicker.value;
    memberWorkflows.hidden = !member;
    const blocked = memberRestrictions[member] || [];
    for (const box of memberChecks)
        box.checked = blocked.includes(box.value);
}
memberPicker.onchange = showMember;
memberWorkflows.onchange = () => {
    memberRestrictions[memberPicker.value] = memberChecks.filter(box => box.checked).map(box => box.value);
};
function show(policy) {
    revision = policy.revision;
    const selected = memberPicker.value;
    memberRestrictions = policy.settings.member_restrictions;
    memberPicker.replaceChildren(new Option("Choose a member", ""), ...policy.members.map(member => new Option(`${member.name} (${member.email}) · ${roleLabels[member.role]}`, member.id)));
    if (policy.members.some(member => member.id === selected))
        memberPicker.value = selected;
    showMember();
    for (const row of workflows) {
        const rule = policy.settings.features[row.feature];
        row.enabled.checked = rule.enabled;
        row.administrators.checked = rule.administrators;
    }
    dictionary.value = policy.settings.dictionary.map(({ language, source, preferred }) => [language, source, preferred].join("\t")).join("\n");
    questions.checked = policy.settings.viewer_questions;
    const { limit, completed, backends } = policy.usage;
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
function fail(error) {
    status.textContent = error instanceof Error ? error.message : String(error);
}
async function open() {
    try {
        const response = await checked(await teamRequest("ai", "GET", {}, credential));
        show(await response.json());
        if (credential !== sessionMarker)
            sessionStorage.setItem("cueporchOperator", credential);
        status.textContent = "";
    }
    catch (error) {
        fail(error);
    }
}
access.onsubmit = event => {
    event.preventDefault();
    credential = key.value;
    access.reset();
    void open();
};
form.onsubmit = async (event) => {
    event.preventDefault();
    save.disabled = true;
    try {
        const entries = dictionary.value.split("\n").filter(line => line.trim()).map(line => {
            const columns = line.split("\t").map(value => value.trim());
            if (columns.length !== 3 || columns.some(value => !value)) {
                throw new Error("Use three tab-separated fields on each dictionary line.");
            }
            const [language, source, preferred] = columns;
            return { language, source, preferred };
        });
        const features = Object.fromEntries(workflows.map(row => [
            row.feature, { enabled: row.enabled.checked, administrators: row.administrators.checked },
        ]));
        const response = await checked(await teamRequest("ai", "PUT", {
            revision, settings: { features, dictionary: entries, viewer_questions: questions.checked,
                member_restrictions: memberRestrictions,
                result_limit: resultLimit.value === "" ? null : resultLimit.valueAsNumber,
                soft_limits: softLimitValues() },
        }, credential));
        show(await response.json());
        status.textContent = "AI settings saved.";
    }
    catch (error) {
        fail(error);
    }
    finally {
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
    }
    catch (error) {
        fail(error);
    }
    finally {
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
    }
    catch (error) {
        ledgerStatus.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        ledgerCsv.disabled = false;
    }
};
void open();
document.getElementById("appendVocabulary").onclick = () => {
    const fields = ["vocabularyLanguage", "vocabularySource", "vocabularyPreferred"].map(id => document.getElementById(id));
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
