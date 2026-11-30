const field = (id) => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("desktop") || "";
history.replaceState(null, "", location.pathname);
sessionStorage.setItem("desktop", token);
const headers = {
    Authorization: "Bearer " + token,
};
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
        document.getElementById("org").textContent = data.institution;
        document.getElementById("hosting").textContent = data.origin
            ? "Publishing to " + data.origin
            : "Local library ready. Connect a host to publish publicly.";
        setup.hidden = Boolean(data.origin);
    }
}
setup.onsubmit = async (event) => {
    event.preventDefault();
    const logo = field("setupLogo").files?.[0];
    if (!branding.disabled && logo && logo.size > 2_000_000) {
        message.textContent = "Use a JPEG or PNG image up to 2 MB.";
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
    }
    catch {
        message.textContent = "Could not reach CuePorch. Open the application and try again.";
    }
    finally {
        submit.disabled = false;
    }
};
document.getElementById("quit").onclick = async () => {
    if ((await fetch("/desktop/api/quit", { method: "POST", headers })).ok)
        message.textContent = "CuePorch has closed. You can close this tab.";
};
void refresh();
export {};
