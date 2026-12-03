import { checked, teamRequest } from "./team_api.js";
const access = document.querySelector("#sharingPolicyAccess");
const key = access.querySelector("input");
const settings = document.querySelector("#sharingPolicy");
const save = settings.querySelector("button");
const status = document.querySelector("#sharingPolicyStatus");
const roles = Array.from(settings.querySelectorAll("[data-role]"));
const modes = ["private", "password", "unlisted", "public", "embed_only"];
const features = ["domains", "outbound", "file_links"];
const prohibitSearch = settings.querySelector("[name=prohibit_public_search]");
const limitEditing = settings.querySelector("[name=limit_account_editing]");
const organizationSection = document.querySelector("#organizationSharingPolicy");
const organizationTitle = document.querySelector("#organizationSharingPolicyTitle");
const organizationDescription = document.querySelector("#organizationSharingPolicyDescription");
const organizationDecision = document.querySelector("#organizationSharingPolicyDecision");
const acceptOrganization = document.querySelector("#acceptOrganizationSharingPolicy");
const declineOrganization = document.querySelector("#declineOrganizationSharingPolicy");
let revision = "";
let organizationRevision = "";
function checkbox(row, name) {
    return row.querySelector(`input[name=${name}]`);
}
function narrowContributorOptions() {
    const [admin, contributor] = roles;
    for (const field of [...modes, ...features].filter(name => name !== "private")) {
        const option = checkbox(contributor, field);
        option.disabled = !checkbox(admin, field).checked;
        if (option.disabled)
            option.checked = false;
    }
}
function render(policy) {
    revision = policy.revision;
    prohibitSearch.checked = policy.prohibit_public_search;
    limitEditing.checked = policy.limit_account_editing;
    for (const row of roles) {
        const rule = policy.rules[row.dataset.role];
        for (const mode of modes)
            checkbox(row, mode).checked = rule.modes.includes(mode);
        for (const feature of features)
            checkbox(row, feature).checked = rule[feature];
    }
    narrowContributorOptions();
    access.hidden = true;
    settings.hidden = false;
}
function renderOrganizationPolicy(policy) {
    organizationSection.hidden = !policy.available;
    if (!policy.available)
        return;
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
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : String(error);
    }
}
async function decideOrganizationPolicy(accepted) {
    acceptOrganization.disabled = declineOrganization.disabled = true;
    try {
        const response = await checked(await teamRequest(accepted ? "organization-policy/accept" : "organization-policy/decline", "POST", { revision: organizationRevision }, key.value));
        renderOrganizationPolicy(await response.json());
        status.textContent = accepted
            ? "Organization sharing policy accepted for this revision."
            : "Organization sharing policy declined. Your local policy remains unchanged.";
    }
    catch (error) {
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
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : String(error);
    }
}
access.onsubmit = event => { event.preventDefault(); void load(); };
acceptOrganization.onclick = () => { void decideOrganizationPolicy(true); };
declineOrganization.onclick = () => { void decideOrganizationPolicy(false); };
roles[0].onchange = narrowContributorOptions;
settings.onsubmit = async (event) => {
    event.preventDefault();
    save.disabled = true;
    const rules = Object.fromEntries(roles.map(row => [row.dataset.role, {
            modes: modes.filter(mode => checkbox(row, mode).checked),
            ...Object.fromEntries(features.map(feature => [feature, checkbox(row, feature).checked])),
        }]));
    try {
        const response = await checked(await teamRequest("sharing-policy", "PUT", { revision, rules, prohibit_public_search: prohibitSearch.checked, limit_account_editing: limitEditing.checked }, key.value));
        const updated = await response.json();
        render(updated);
        status.textContent = updated.withdrawn
            ? `Sharing restrictions saved. Videos made private: ${updated.withdrawn}.`
            : "Sharing restrictions saved.";
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        save.disabled = false;
    }
};
key.value = sessionStorage.getItem("cueporchOperator") || "";
if (key.value)
    void load();
