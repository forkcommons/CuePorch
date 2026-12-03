const field = (id) => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("desktop") || "";
history.replaceState(null, "", location.pathname);
sessionStorage.setItem("desktop", token);
const headers = {
    Authorization: "Bearer " + token,
};
const ownerHeaders = () => ({
    ...headers,
    "X-CuePorch-Operator": sessionStorage.getItem("cueporchOperator") || "",
});
const message = document.getElementById("message");
const setup = document.querySelector("form");
const branding = document.querySelector("#setupBranding");
const submit = setup.querySelector("button");
let organizationState = null;
async function refresh() {
    const response = await fetch("/desktop/api/status", { headers });
    if (!response.ok) {
        message.textContent =
            "Open CuePorch from the application shortcut to sign in.";
        return;
    }
    const data = await response.json();
    document.getElementById("data").textContent = "Library folder: " + data.data;
    if (data.institution && data.operator) {
        sessionStorage.setItem("cueporchOperator", data.operator);
        document.getElementById("ready").hidden = false;
        field("name").value = data.institution;
        field("name").readOnly = true;
        branding.hidden = branding.disabled = true;
        document.getElementById("org").textContent = data.workspace_name || data.institution;
        document.getElementById("hosting").textContent = data.origin
            ? "Publishing to " + data.origin
            : "Local library ready. Connect a host to publish publicly.";
        document.querySelector("#newWorkspace").hidden = data.can_create === false;
        setup.hidden = Boolean(data.origin);
        localOrganization.hidden = false;
    }
}
setup.onsubmit = async (event) => {
    event.preventDefault();
    const logoInput = field("setupLogo");
    const logo = logoInput.files?.[0];
    const logoLimit = Number(logoInput.dataset.maxBytes);
    if (!branding.disabled && logo && logo.size > logoLimit) {
        message.textContent = `Use a JPEG or PNG image up to ${logoLimit / 1_000_000} MB.`;
        return;
    }
    submit.disabled = true;
    message.textContent =
        "Setting up your library. A new video host can take several minutes.";
    try {
        const response = await fetch("/desktop/api/setup", {
            method: "POST", headers, body: new FormData(setup),
        });
        if (!response.ok) {
            message.textContent =
                new DOMParser()
                    .parseFromString(await response.text(), "text/html")
                    .querySelector("p")?.textContent ||
                    "Setup failed. Check the workspace details and try again.";
            return;
        }
        field("password").value = "";
        field("setupLogo").value = "";
        message.textContent = "Setup saved.";
        await refresh();
        await showWorkspaces();
        await refreshOrganization();
    }
    catch {
        message.textContent = "Could not reach CuePorch. Open the application and try again.";
    }
    finally {
        submit.disabled = false;
    }
};
const renameWorkspace = document.querySelector("#renameWorkspaceForm");
renameWorkspace.onsubmit = async (event) => {
    event.preventDefault();
    const name = String(new FormData(renameWorkspace).get("name") || "").trim();
    const button = renameWorkspace.querySelector("button");
    button.disabled = true;
    try {
        const response = await fetch("/desktop/api/workspace", {
            method: "PATCH",
            headers: { ...ownerHeaders(), "Content-Type": "application/json" },
            body: JSON.stringify({ name }),
        });
        if (!response.ok) {
            message.textContent = new DOMParser().parseFromString(await response.text(), "text/html").querySelector("p")?.textContent || "Could not rename this workspace.";
            return;
        }
        const result = await response.json();
        document.getElementById("org").textContent = result.name || name;
        renameWorkspace.reset();
        message.textContent = "Workspace renamed.";
    }
    catch {
        message.textContent = "Could not rename this workspace. Try again.";
    }
    finally {
        button.disabled = false;
    }
};
document.getElementById("quit").onclick = async () => {
    if ((await fetch("/desktop/api/quit", { method: "POST", headers })).ok)
        message.textContent = "CuePorch has closed. You can close this tab.";
};
async function showWorkspaces() {
    const result = await fetch("/desktop/api/workspaces", { headers: ownerHeaders() });
    if (!result.ok)
        return;
    const list = document.getElementById("workspaceList");
    const entries = (await result.json()).workspaces;
    list.replaceChildren();
    for (const entry of entries) {
        const item = document.createElement("li");
        const open = document.createElement("button");
        open.type = "button";
        open.textContent = "Open " + entry.name;
        open.onclick = async () => {
            open.disabled = true;
            try {
                const reply = await fetch("/desktop/api/workspaces/" + entry.id + "/open", {
                    method: "POST", headers: ownerHeaders(),
                });
                if (!reply.ok)
                    throw new Error();
                location.assign((await reply.json()).url);
            }
            catch {
                message.textContent = "Could not open this workspace. Try again.";
            }
            finally {
                open.disabled = false;
            }
        };
        item.append(open);
        list.append(item);
    }
}
const organizationNoOrganization = document.getElementById("organizationNoOrganization");
const localOrganization = document.getElementById("localOrganization");
const organizationReady = document.getElementById("organizationReady");
const organizationName = document.getElementById("organizationName");
const organizationCurrent = document.getElementById("organizationCurrent");
const organizationWorkspaces = document.getElementById("organizationWorkspaces");
const organizationHistory = document.getElementById("organizationHistory");
const organizationEvents = document.getElementById("organizationEvents");
const createOrganization = document.querySelector("#createOrganization");
const enrollOrganization = document.getElementById("enrollOrganization");
const leaveOrganization = document.getElementById("leaveOrganization");
function organizationStateLabel(state) {
    if (state === "active")
        return "available";
    if (state === "missing")
        return "missing";
    if (state === "conflict")
        return "identity conflict";
    if (state === "unenrolled")
        return "not enrolled";
    return state;
}
async function organizationError(response, fallback) {
    const text = new DOMParser().parseFromString(await response.text(), "text/html")
        .querySelector("p")?.textContent;
    return text || fallback;
}
async function removeOrganizationWorkspace(workspace) {
    try {
        const response = await fetch("/desktop/api/organization/workspaces/" + workspace, {
            method: "DELETE", headers: ownerHeaders(),
        });
        if (!response.ok) {
            message.textContent = await organizationError(response, "Could not remove this workspace from the directory.");
            return;
        }
        message.textContent = "Workspace removed from the directory. Its files and accounts are unchanged.";
        await refreshOrganization();
    }
    catch {
        message.textContent = "Could not remove this workspace from the directory. Try again.";
    }
}
async function refreshOrganization() {
    const response = await fetch("/desktop/api/organization", { headers: ownerHeaders() });
    if (!response.ok) {
        organizationNoOrganization.hidden = false;
        organizationNoOrganization.textContent = "The local organization directory is unavailable.";
        organizationReady.hidden = true;
        createOrganization.hidden = true;
        return;
    }
    const data = await response.json();
    organizationState = data;
    if (!data.organization) {
        organizationNoOrganization.hidden = false;
        organizationNoOrganization.textContent = data.can_create
            ? "No local organization has been created."
            : "No local organization is available. Create one from the primary workspace.";
        organizationReady.hidden = true;
        createOrganization.hidden = !data.can_create;
        return;
    }
    organizationNoOrganization.hidden = true;
    createOrganization.hidden = true;
    organizationReady.hidden = false;
    organizationName.textContent = data.organization.name;
    organizationCurrent.textContent = data.identity_missing
        ? "This workspace's identity file is missing. Restore workspace.json from a backup."
        : data.current.enrolled
            ? "This workspace is enrolled."
            : "This workspace is not enrolled.";
    enrollOrganization.hidden = !data.current.can_enroll;
    leaveOrganization.hidden = !data.current.can_unenroll;
    organizationWorkspaces.replaceChildren();
    if (data.owner_view) {
        for (const entry of data.workspaces) {
            const item = document.createElement("li");
            const label = document.createElement("span");
            label.textContent = entry.name + " (" + organizationStateLabel(entry.state) + ")";
            item.append(label);
            if (entry.can_unenroll) {
                const remove = document.createElement("button");
                remove.type = "button";
                remove.textContent = "Remove from directory";
                remove.onclick = () => removeOrganizationWorkspace(entry.workspace);
                item.append(" ", remove);
            }
            organizationWorkspaces.append(item);
        }
    }
    organizationEvents.replaceChildren();
    for (const event of data.events) {
        const item = document.createElement("li");
        const action = event.action === "workspace_enrolled"
            ? "Enrolled"
            : event.action === "workspace_unenrolled"
                ? "Removed from directory"
                : "Created organization";
        item.textContent = action + " · " + new Date(event.at * 1000).toLocaleString();
        organizationEvents.append(item);
    }
    organizationHistory.hidden = !data.events.length;
}
createOrganization.onsubmit = async (event) => {
    event.preventDefault();
    const name = String(new FormData(createOrganization).get("organization") || "").trim();
    const button = createOrganization.querySelector("button");
    button.disabled = true;
    try {
        const response = await fetch("/desktop/api/organization", {
            method: "POST",
            headers: { ...ownerHeaders(), "Content-Type": "application/json" },
            body: JSON.stringify({ name }),
        });
        if (!response.ok) {
            message.textContent = await organizationError(response, "Could not create the local organization.");
            return;
        }
        createOrganization.reset();
        message.textContent = "Local organization created.";
        await refreshOrganization();
    }
    catch {
        message.textContent = "Could not create the local organization. Try again.";
    }
    finally {
        button.disabled = false;
    }
};
enrollOrganization.onclick = async () => {
    enrollOrganization.disabled = true;
    try {
        const response = await fetch("/desktop/api/organization/workspaces", {
            method: "POST", headers: ownerHeaders(),
        });
        if (!response.ok) {
            message.textContent = await organizationError(response, "Could not add this workspace to the directory.");
            return;
        }
        message.textContent = "Workspace added to the directory. Access and accounts are unchanged.";
        await refreshOrganization();
    }
    catch {
        message.textContent = "Could not add this workspace to the directory. Try again.";
    }
    finally {
        enrollOrganization.disabled = false;
    }
};
leaveOrganization.onclick = async () => {
    const workspace = organizationState?.current.workspace;
    if (!workspace)
        return;
    leaveOrganization.disabled = true;
    try {
        await removeOrganizationWorkspace(workspace);
    }
    finally {
        leaveOrganization.disabled = false;
    }
};
const createWorkspace = document.querySelector("#newWorkspace");
createWorkspace.onsubmit = async (event) => {
    event.preventDefault();
    const name = String(new FormData(createWorkspace).get("workspace") || "").trim();
    const button = createWorkspace.querySelector("button");
    button.disabled = true;
    try {
        const response = await fetch("/desktop/api/workspaces/" + crypto.randomUUID(), {
            method: "PUT",
            headers: { ...ownerHeaders(), "Content-Type": "application/json" },
            body: JSON.stringify({ name }),
        });
        if (!response.ok) {
            message.textContent = new DOMParser().parseFromString(await response.text(), "text/html").querySelector("p")?.textContent || "Could not create workspace.";
            return;
        }
        createWorkspace.reset();
        message.textContent = "Workspace created.";
    }
    catch {
        message.textContent = "Check the workspace list before trying again.";
    }
    finally {
        button.disabled = false;
        await showWorkspaces();
    }
};
void refresh().then(async () => {
    await showWorkspaces();
    await refreshOrganization();
});
export {};
