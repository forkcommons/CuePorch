import { checked, teamRequest } from "./team_api.js";
const access = document.querySelector("#workspaceLinkAccess");
const key = access.querySelector("input");
const directory = document.querySelector("#workspaceLinkDirectory");
const status = document.querySelector("#workspaceLinkStatus");
const selector = document.querySelector("#workspaceLinkSelector");
const editor = document.querySelector("#workspaceLinkForm");
const title = editor.querySelector("[name=name]");
const origin = editor.querySelector("[name=origin]");
const groups = document.querySelector("#workspaceLinkGroups");
const remove = document.querySelector("#deleteWorkspaceLink");
const policy = document.querySelector("#workspaceGroupPolicy");
const policyStatus = document.querySelector("#workspaceGroupPolicyStatus");
const issue = document.querySelector("#workspaceIssueGroupGrant");
const apply = document.querySelector("#workspaceApplyGroupGrant");
const newGrant = document.querySelector("#workspaceGrantCreated");
const grantValue = newGrant.querySelector("input");
const targetGroup = issue.elements.namedItem("group");
const sourceGroup = apply.elements.namedItem("group");
const destination = apply.elements.namedItem("workspace");
const token = apply.elements.namedItem("token");
const activeGrants = document.querySelector("#workspaceGroupGrants");
let data;
let policies;
let working = false;
function current() {
    return data.workspaces.find(workspace => workspace.id === selector.value);
}
function show() {
    const workspace = current();
    title.value = workspace?.name || "";
    origin.value = workspace?.origin || "";
    remove.disabled = !workspace;
    groups.replaceChildren(...data.groups.map(group => {
        const label = document.createElement("label");
        const input = document.createElement("input");
        input.name = "group";
        input.type = "checkbox";
        input.value = group.id;
        input.checked = workspace?.groups.includes(group.id) ?? false;
        label.append(input, " ", group.name);
        return label;
    }));
}
async function call(path = "", method = "GET", body = {}) {
    return checked(await teamRequest("workspace-links" + path, method, body, key.value));
}
async function load(id = selector.value) {
    data = await (await call()).json();
    selector.replaceChildren(new Option("New workspace link", ""), ...data.workspaces.map(workspace => new Option(workspace.name, workspace.id)));
    if (data.workspaces.some(workspace => workspace.id === id))
        selector.value = id;
    show();
    directory.hidden = false;
    access.hidden = true;
    await loadPolicy();
}
async function policyCall(path = "", method = "GET", body = {}) {
    return checked(await teamRequest("workspace-policy" + path, method, body, key.value));
}
async function policyAction(action) {
    policy.inert = true;
    policyStatus.textContent = "";
    try {
        policyStatus.textContent = await action();
    }
    catch (error) {
        policyStatus.textContent = error.message;
    }
    finally {
        policy.inert = false;
    }
}
async function loadPolicy() {
    const response = await teamRequest("workspace-policy", "GET", {}, key.value);
    policy.hidden = response.status === 403;
    if (policy.hidden)
        return;
    policies = await (await checked(response)).json();
    for (const [select, entries] of [[targetGroup, policies.groups], [sourceGroup, policies.sources],
        [destination, policies.destinations]]) {
        select.replaceChildren(new Option("Choose…", ""), ...entries.map(item => new Option(item.name, item.id)));
    }
    issue.hidden = !policies.available || !policies.groups.length;
    apply.hidden = !policies.available || !policies.sources.length || !policies.destinations.length;
    policyStatus.textContent = policies.available ? "" : "Enable SAML and SCIM on the workspace HTTPS address to manage organization groups.";
    activeGrants.replaceChildren(...policies.grants.map(grant => {
        const item = document.createElement("li");
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = `Revoke grant for ${grant.name}`;
        button.onclick = () => void policyAction(async () => {
            await policyCall(`/grants/${grant.id}`, "DELETE", { revision: grant.revision });
            newGrant.hidden = true;
            grantValue.value = "";
            await loadPolicy();
            return "Group grant revoked and assigned membership removed.";
        });
        item.append(button);
        return item;
    }));
}
issue.onsubmit = event => {
    event.preventDefault();
    const group = policies.groups.find(value => value.id === targetGroup.value);
    if (!group)
        return;
    void policyAction(async () => {
        const result = await (await policyCall(`/grants/${group.id}`, "POST", { revision: group.revision })).json();
        await loadPolicy();
        newGrant.hidden = false;
        grantValue.value = result.token;
        return "Group grant issued. Copy it before leaving this page.";
    });
};
apply.onsubmit = event => {
    event.preventDefault();
    const body = { group: sourceGroup.value, workspace: destination.value, token: token.value };
    token.value = "";
    void policyAction(async () => {
        const { applied, unmatched } = await (await policyCall("/apply", "POST", body)).json();
        return `${applied} matching members assigned. ${unmatched} members are not active in the destination directory.`;
    });
};
async function run(action, done = "") {
    if (working)
        return;
    working = true;
    status.textContent = "";
    try {
        await action();
        status.textContent = done;
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        working = false;
    }
}
access.onsubmit = event => {
    event.preventDefault();
    void run(async () => {
        await load();
        sessionStorage.setItem("cueporchOperator", key.value);
    });
};
selector.onchange = show;
editor.onsubmit = event => {
    event.preventDefault();
    void run(async () => {
        const workspace = current();
        const body = { name: title.value, origin: origin.value, groups: new FormData(editor).getAll("group"),
            revision: workspace?.revision };
        const { id } = await (await call(workspace ? `/${workspace.id}` : "", workspace ? "PUT" : "POST", body)).json();
        await load(id);
    }, "Workspace link saved.");
};
remove.onclick = () => void run(async () => {
    const workspace = current();
    if (!workspace)
        return;
    await call(`/${workspace.id}`, "DELETE", { revision: workspace.revision });
    await load("");
}, "Workspace link removed.");
document.querySelector("#reloadWorkspaceLinks").onclick = () => void run(() => load());
key.value = sessionStorage.getItem("cueporchOperator") || "";
if (key.value)
    void run(() => load());
