import {checked, teamRequest} from "./team_api.js";

interface SharingRule {modes: string[]; domains: boolean; outbound: boolean; file_links: boolean}
interface FolderOption {id: string; title: string}
interface Policy {
  revision: string;
  rules: Record<string, SharingRule>;
  scopes?: Record<string, Record<string, SharingRule>>;
  folders?: FolderOption[];
  withdrawn: number;
  prohibit_public_search: boolean;
  limit_account_editing: boolean;
}
interface OrganizationPolicy {
  available: boolean;
  revision?: string;
  title?: string;
  description?: string;
  decision?: "accepted" | "declined" | "pending";
  rules?: Record<string, SharingRule>;
  scopes?: Record<string, Record<string, SharingRule>>;
}

const access = document.querySelector<HTMLFormElement>("#sharingPolicyAccess")!;
const key = access.querySelector<HTMLInputElement>("input")!;
const settings = document.querySelector<HTMLFormElement>("#sharingPolicy")!;
const save = settings.querySelector<HTMLButtonElement>("button")!;
const status = document.querySelector<HTMLElement>("#sharingPolicyStatus")!;
const roles = Array.from(settings.querySelectorAll<HTMLFieldSetElement>("[data-role]"));
const modes = ["private", "password", "unlisted", "public", "embed_only"];
const features = ["domains", "outbound", "file_links"] as const;
const roleOrder = ["admin", "contributor_plus", "contributor", "viewer"] as const;
type Role = typeof roleOrder[number];
const roleLabels: Record<Role, string> = {
  admin: "Administrators",
  contributor_plus: "Contributors Plus",
  contributor: "Contributors",
  viewer: "Viewers",
};
const parents: Record<Role, Role[]> = {
  admin: [],
  contributor_plus: ["admin"],
  contributor: ["admin", "contributor_plus"],
  viewer: ["admin", "contributor_plus", "contributor"],
};
const scopeForm = document.querySelector<HTMLFormElement>("#sharingPolicyScopeForm")!;
const scopeFolder = document.querySelector<HTMLSelectElement>("#sharingPolicyScopeFolder")!;
const scopeSave = document.querySelector<HTMLButtonElement>("#sharingPolicyScopeSave")!;
const clearScope = document.querySelector<HTMLButtonElement>("#clearSharingPolicyScope")!;
const scopeList = document.querySelector<HTMLUListElement>("#sharingPolicyScopeList")!;
const prohibitSearch = settings.querySelector<HTMLInputElement>("[name=prohibit_public_search]")!;
const limitEditing = settings.querySelector<HTMLInputElement>("[name=limit_account_editing]")!;
const organizationSection = document.querySelector<HTMLElement>("#organizationSharingPolicy")!;
const organizationTitle = document.querySelector<HTMLElement>("#organizationSharingPolicyTitle")!;
const organizationDescription = document.querySelector<HTMLElement>("#organizationSharingPolicyDescription")!;
const organizationDecision = document.querySelector<HTMLElement>("#organizationSharingPolicyDecision")!;
const acceptOrganization = document.querySelector<HTMLButtonElement>("#acceptOrganizationSharingPolicy")!;
const declineOrganization = document.querySelector<HTMLButtonElement>("#declineOrganizationSharingPolicy")!;
let revision = "";
let organizationRevision = "";
let lastRules: Record<string, SharingRule> = {};
let lastScopes: Record<string, Record<string, SharingRule>> = {};
let folders: FolderOption[] = [];
const explicitRoles = new Set<Role>();

const mainRows = new Map<Role, HTMLFieldSetElement>();
for (const row of roles) {
  const name = row.dataset.role;
  if (name && (roleOrder as readonly string[]).includes(name)) mainRows.set(name as Role, row);
}
const scopeRows = new Map<Role, HTMLFieldSetElement>();
for (const row of Array.from(scopeForm.querySelectorAll<HTMLFieldSetElement>("[data-scope-role]"))) {
  const name = row.dataset.scopeRole;
  if (name && (roleOrder as readonly string[]).includes(name)) scopeRows.set(name as Role, row);
}

const UNRESTRICTED: SharingRule = {modes: [...modes], domains: true, outbound: true, file_links: true};
const CONTRIBUTOR_DEFAULT: SharingRule = {modes: ["private"], domains: false, outbound: false, file_links: false};

function checkbox(row: HTMLFieldSetElement, name: string) {
  return row.querySelector<HTMLInputElement>(`input[name="${name}"]`)!;
}

function cloneRule(rule: SharingRule): SharingRule {
  return {
    modes: modes.filter(mode => rule.modes.includes(mode)),
    domains: rule.domains === true,
    outbound: rule.outbound === true,
    file_links: rule.file_links === true,
  };
}

function sameRule(left: SharingRule, right: SharingRule) {
  return left.modes.length === right.modes.length
    && modes.every(mode => left.modes.includes(mode) === right.modes.includes(mode))
    && features.every(feature => left[feature] === right[feature]);
}

function effectiveBase(rules: Record<string, SharingRule>): Record<Role, SharingRule> {
  const admin = cloneRule(rules.admin ?? UNRESTRICTED);
  const contributor = cloneRule(rules.contributor ?? CONTRIBUTOR_DEFAULT);
  return {
    admin,
    contributor_plus: cloneRule(rules.contributor_plus ?? contributor),
    contributor,
    viewer: cloneRule(rules.viewer ?? CONTRIBUTOR_DEFAULT),
  };
}

function setRow(row: HTMLFieldSetElement, rule: SharingRule) {
  for (const mode of modes) checkbox(row, mode).checked = mode === "private" || rule.modes.includes(mode);
  for (const feature of features) checkbox(row, feature).checked = rule[feature];
}

function readRow(row: HTMLFieldSetElement): SharingRule {
  return {
    modes: modes.filter(mode => mode === "private" || checkbox(row, mode).checked),
    domains: checkbox(row, "domains").checked,
    outbound: checkbox(row, "outbound").checked,
    file_links: checkbox(row, "file_links").checked,
  };
}

function syncRows(rows: Map<Role, HTMLFieldSetElement>) {
  const mirrorPlus = rows === mainRows && !explicitRoles.has("contributor_plus");
  if (mirrorPlus) {
    const contributor = rows.get("contributor");
    const plus = rows.get("contributor_plus");
    if (contributor && plus) setRow(plus, readRow(contributor));
  }
  for (const role of roleOrder) {
    const row = rows.get(role);
    if (!row) continue;
    const roleParents = mirrorPlus && role === "contributor"
      ? parents[role].filter(parent => parent !== "contributor_plus")
      : parents[role];
    for (const field of [...modes, ...features]) {
      if (field === "private") continue;
      const option = checkbox(row, field);
      const allowed = roleParents.every(parent => {
        const parentRow = rows.get(parent);
        return !parentRow || checkbox(parentRow, field).checked;
      });
      option.disabled = !allowed;
      if (!allowed) option.checked = false;
    }
  }
}

function normalizeScopes(raw: Record<string, Record<string, SharingRule>>) {
  const result: Record<string, Record<string, SharingRule>> = {};
  for (const [key, values] of Object.entries(raw)) {
    const id = key.startsWith("folder:") ? key.slice(7) : key;
    if (!id || !values || typeof values !== "object") continue;
    result[id] = values;
  }
  return result;
}

function cloneScopes(raw: Record<string, Record<string, SharingRule>>) {
  const result: Record<string, Record<string, SharingRule>> = {};
  for (const [id, values] of Object.entries(raw)) {
    const selected: Record<string, SharingRule> = {};
    for (const [role, rule] of Object.entries(values)) {
      if (rule && typeof rule === "object") selected[role] = cloneRule(rule);
    }
    result[id] = selected;
  }
  return result;
}

function collectedMainRules(): Record<string, SharingRule> {
  const admin = mainRows.get("admin");
  const plus = mainRows.get("contributor_plus");
  const contributor = mainRows.get("contributor");
  const viewer = mainRows.get("viewer");
  if (!admin || !plus || !contributor || !viewer) return {};
  const rules: Record<string, SharingRule> = {
    admin: readRow(admin),
    contributor: readRow(contributor),
  };
  const plusRule = readRow(plus);
  if (explicitRoles.has("contributor_plus")) {
    rules.contributor_plus = plusRule;
  }
  const viewerRule = readRow(viewer);
  if (explicitRoles.has("viewer")) {
    rules.viewer = viewerRule;
  }
  return rules;
}

function loadScope() {
  const id = scopeFolder.value;
  if (!id) return;
  const base = effectiveBase(collectedMainRules());
  const existing = lastScopes[id];
  for (const role of roleOrder) {
    const row = scopeRows.get(role);
    if (!row) continue;
    setRow(row, existing && existing[role] ? cloneRule(existing[role]) : cloneRule(base[role]));
  }
  syncRows(scopeRows);
}

function renderScopeList() {
  scopeList.replaceChildren(...Object.entries(lastScopes).map(([id, values]) => {
    const folder = folders.find(item => item.id === id);
    const row = document.createElement("li");
    const selected = Object.keys(values)
      .filter((role): role is Role => (roleOrder as readonly string[]).includes(role))
      .map(role => roleLabels[role]);
    row.textContent = `${folder?.title || id}: ${selected.length ? selected.join(", ") : "narrowed rules"}`;
    return row;
  }));
}

function renderScopes() {
  scopeForm.hidden = folders.length === 0;
  if (folders.length === 0) return;
  const previous = scopeFolder.value;
  scopeFolder.replaceChildren(...folders.map(folder => new Option(folder.title, folder.id)));
  if (folders.some(folder => folder.id === previous)) scopeFolder.value = previous;
  renderScopeList();
  loadScope();
}

function render(policy: Policy) {
  revision = policy.revision;
  prohibitSearch.checked = policy.prohibit_public_search;
  limitEditing.checked = policy.limit_account_editing;
  lastRules = policy.rules || {};
  lastScopes = cloneScopes(normalizeScopes(policy.scopes || {}));
  explicitRoles.clear();
  if ("contributor_plus" in lastRules) explicitRoles.add("contributor_plus");
  if ("viewer" in lastRules) explicitRoles.add("viewer");
  if (policy.folders) folders = policy.folders;
  const base = effectiveBase(lastRules);
  for (const role of roleOrder) {
    const row = mainRows.get(role);
    if (row) setRow(row, base[role]);
  }
  syncRows(mainRows);
  access.hidden = true;
  settings.hidden = false;
  renderScopes();
}

function renderOrganizationPolicy(policy: OrganizationPolicy) {
  organizationSection.hidden = !policy.available;
  if (!policy.available) return;
  organizationRevision = policy.revision || "";
  organizationTitle.textContent = policy.title || "Organization sharing policy";
  organizationDescription.textContent = policy.description || "";
  const decision = policy.decision || "pending";
  organizationDecision.textContent = decision === "accepted"
    ? "Accepted. This exact revision now restricts new Contributor and Viewer sharing choices; existing visibility is unchanged."
    : decision === "declined"
      ? "Declined. Your local sharing policy remains unchanged."
      : "Not yet accepted. Your local sharing policy remains unchanged until you accept this revision.";
  acceptOrganization.disabled = decision === "accepted";
  declineOrganization.disabled = decision === "declined";
}

async function loadOrganizationPolicy() {
  try {
    const response = await checked(await teamRequest("organization-policy", "GET", {}, key.value));
    renderOrganizationPolicy(await response.json());
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : String(error);
  }
}

async function decideOrganizationPolicy(accepted: boolean) {
  acceptOrganization.disabled = declineOrganization.disabled = true;
  try {
    const response = await checked(await teamRequest(
      accepted ? "organization-policy/accept" : "organization-policy/decline",
      "POST", {revision: organizationRevision}, key.value,
    ));
    renderOrganizationPolicy(await response.json());
    status.textContent = accepted
      ? "Organization sharing policy accepted for this revision."
      : "Organization sharing policy declined. Your local policy remains unchanged.";
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : String(error);
    await loadOrganizationPolicy();
  }
}

async function savePolicy(body: object) {
  save.disabled = true;
  scopeSave.disabled = true;
  try {
    const response = await checked(await teamRequest("sharing-policy", "PUT", body, key.value));
    const updated: Policy = await response.json();
    render(updated);
    status.textContent = updated.withdrawn
      ? `Sharing restrictions saved. Videos made private: ${updated.withdrawn}.`
      : "Sharing restrictions saved.";
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : String(error);
  } finally {
    save.disabled = false;
    scopeSave.disabled = false;
  }
}

async function load() {
  try {
    const response = await checked(await teamRequest("sharing-policy", "GET", {}, key.value));
    render(await response.json());
    await loadOrganizationPolicy();
    sessionStorage.setItem("cueporchOperator", key.value);
    status.textContent = "";
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : String(error);
  }
}

access.onsubmit = event => { event.preventDefault(); void load(); };
acceptOrganization.onclick = () => { void decideOrganizationPolicy(true); };
declineOrganization.onclick = () => { void decideOrganizationPolicy(false); };
for (const [role, row] of mainRows) row.onchange = () => {
  if (role === "contributor_plus" || role === "viewer") explicitRoles.add(role);
  syncRows(mainRows);
};
for (const row of Array.from(scopeRows.values())) row.onchange = () => syncRows(scopeRows);
scopeFolder.onchange = loadScope;
settings.onsubmit = event => {
  event.preventDefault();
  void savePolicy({
    revision,
    rules: collectedMainRules(),
    prohibit_public_search: prohibitSearch.checked,
    limit_account_editing: limitEditing.checked,
  });
};
scopeForm.onsubmit = event => {
  event.preventDefault();
  const id = scopeFolder.value;
  if (!id) return;
  const base = effectiveBase(collectedMainRules());
  const scoped: Record<string, SharingRule> = {};
  const existing = lastScopes[id] || {};
  for (const role of roleOrder) {
    const row = scopeRows.get(role);
    if (!row) continue;
    const rule = readRow(row);
    if (role in existing || !sameRule(rule, base[role])) scoped[role] = rule;
  }
  const scopes = cloneScopes(lastScopes);
  if (Object.keys(scoped).length) scopes[id] = scoped;
  else delete scopes[id];
  void savePolicy({
    revision,
    rules: collectedMainRules(),
    scopes,
    prohibit_public_search: prohibitSearch.checked,
    limit_account_editing: limitEditing.checked,
  });
};
clearScope.onclick = () => {
  const id = scopeFolder.value;
  if (!id || !(id in lastScopes)) return;
  const scopes = cloneScopes(lastScopes);
  delete scopes[id];
  void savePolicy({
    revision,
    rules: collectedMainRules(),
    scopes,
    prohibit_public_search: prohibitSearch.checked,
    limit_account_editing: limitEditing.checked,
  });
};

key.value = sessionStorage.getItem("cueporchOperator") || "";
if (key.value) void load();
