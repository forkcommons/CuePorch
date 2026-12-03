import {checked, teamRequest} from "./team_api.js";

interface SharingRule {modes: string[]; domains: boolean; outbound: boolean; file_links: boolean}
interface Policy {revision: string; rules: Record<string, SharingRule>; withdrawn: number; prohibit_public_search: boolean; limit_account_editing: boolean}
interface OrganizationPolicy {
  available: boolean;
  revision?: string;
  title?: string;
  description?: string;
  decision?: "accepted" | "declined" | "pending";
  rules?: {contributor?: SharingRule};
}

const access = document.querySelector<HTMLFormElement>("#sharingPolicyAccess")!;
const key = access.querySelector<HTMLInputElement>("input")!;
const settings = document.querySelector<HTMLFormElement>("#sharingPolicy")!;
const save = settings.querySelector<HTMLButtonElement>("button")!;
const status = document.querySelector<HTMLElement>("#sharingPolicyStatus")!;
const roles = Array.from(settings.querySelectorAll<HTMLFieldSetElement>("[data-role]"));
const modes = ["private", "password", "unlisted", "public", "embed_only"];
const features = ["domains", "outbound", "file_links"] as const;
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

function checkbox(row: HTMLFieldSetElement, name: string) {
  return row.querySelector<HTMLInputElement>(`input[name=${name}]`)!;
}

function narrowContributorOptions() {
  const [admin, contributor] = roles;
  for (const field of [...modes, ...features].filter(name => name !== "private")) {
    const option = checkbox(contributor, field);
    option.disabled = !checkbox(admin, field).checked;
    if (option.disabled) option.checked = false;
  }
}

function render(policy: Policy) {
  revision = policy.revision;
  prohibitSearch.checked = policy.prohibit_public_search;
  limitEditing.checked = policy.limit_account_editing;
  for (const row of roles) {
    const rule = policy.rules[row.dataset.role!];
    for (const mode of modes) checkbox(row, mode).checked = rule.modes.includes(mode);
    for (const feature of features) checkbox(row, feature).checked = rule[feature];
  }
  narrowContributorOptions();
  access.hidden = true;
  settings.hidden = false;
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
roles[0].onchange = narrowContributorOptions;
settings.onsubmit = async event => {
  event.preventDefault();
  save.disabled = true;
  const rules = Object.fromEntries(roles.map(row => [row.dataset.role, {
    modes: modes.filter(mode => checkbox(row, mode).checked),
    ...Object.fromEntries(features.map(feature => [feature, checkbox(row, feature).checked])),
  }]));
  try {
    const response = await checked(await teamRequest("sharing-policy", "PUT", {revision, rules, prohibit_public_search: prohibitSearch.checked, limit_account_editing: limitEditing.checked}, key.value));
    const updated: Policy = await response.json();
    render(updated);
    status.textContent = updated.withdrawn
      ? `Sharing restrictions saved. Videos made private: ${updated.withdrawn}.`
      : "Sharing restrictions saved.";
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : String(error);
  } finally {
    save.disabled = false;
  }
};

key.value = sessionStorage.getItem("cueporchOperator") || "";
if (key.value) void load();
