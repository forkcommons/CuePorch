import {checked, roleLabels, sessionMarker, teamRequest, type Member} from "./team_api.js";

interface Rule { enabled: boolean; administrators: boolean }
interface Term { language: string; source: string; preferred: string }
interface Settings {
  features: Record<string, Rule>;
  member_restrictions: Record<string, string[]>;
  dictionary: Term[];
  viewer_questions: boolean;
  result_limit: number | null;
}
interface Usage {
  limit: number | null;
  completed: number;
  backends: {backend: string; model: string; completed: number}[];
}
interface Policy { revision: string; settings: Settings; usage: Usage; members: Member[] }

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
        result_limit: resultLimit.value === "" ? null : resultLimit.valueAsNumber},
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
