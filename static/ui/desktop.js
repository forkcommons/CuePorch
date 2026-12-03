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
void refresh().then(showWorkspaces);
export {};
