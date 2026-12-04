const form = document.querySelector("#organizationSignIn");
const login = document.querySelector("#organizationLogin");
const password = document.querySelector("#organizationPassword");
const message = document.querySelector("#organizationMessage");
const view = document.querySelector("#organizationMemberView");
const name = document.querySelector("#organizationMemberName");
const organization = document.querySelector("#organizationMemberOrganization");
const memberLogin = document.querySelector("#organizationMemberLogin");
const role = document.querySelector("#organizationMemberRole");
const state = document.querySelector("#organizationMemberState");
const joined = document.querySelector("#organizationMemberJoined");
const signOut = document.querySelector("#organizationSignOut");
const linkList = document.querySelector("#organizationLinkList");
const linkMessage = document.querySelector("#organizationLinkMessage");
const button = form.querySelector("button");
const mutationHeaders = { "X-CuePorch-Organization": "1" };
function linkLabel(value) {
    return value.replaceAll("_", " ");
}
async function loadLinks() {
    if (!linkList || !linkMessage)
        return;
    linkMessage.textContent = "";
    try {
        const response = await fetch("/api/organization/links", { cache: "no-store" });
        if (!response.ok) {
            linkMessage.textContent = "Workspace account links are unavailable right now.";
            return;
        }
        const data = await response.json();
        linkList.replaceChildren();
        if (data.links.length === 0) {
            const empty = document.createElement("li");
            empty.textContent = "No workspace accounts are linked to this organization membership.";
            linkList.append(empty);
            return;
        }
        for (const link of data.links) {
            const item = document.createElement("li");
            const title = document.createElement("strong");
            title.textContent = link.workspace.name + ": " + linkLabel(link.state);
            item.append(title);
            if (link.state === "proposed") {
                const cancel = document.createElement("button");
                cancel.type = "button";
                cancel.textContent = "Cancel pending link";
                cancel.onclick = () => void linkAction(link, "cancel");
                item.append(" ", cancel);
            }
            else if (link.state === "active") {
                const unlink = document.createElement("button");
                unlink.type = "button";
                unlink.textContent = "Unlink this account";
                unlink.onclick = () => void linkAction(link, "unlink");
                item.append(" ", unlink);
            }
            linkList.append(item);
        }
    }
    catch {
        linkMessage.textContent = "Workspace account links are unavailable right now.";
    }
}
async function linkAction(link, action) {
    if (!linkMessage)
        return;
    linkMessage.textContent = action === "cancel" ? "Canceling the pending link..." : "Unlinking the account...";
    try {
        const response = await fetch("/api/organization/links/" + link.id + "/" + action, {
            method: "POST",
            headers: mutationHeaders,
        });
        if (!response.ok && response.status !== 401) {
            linkMessage.textContent = "Could not update the workspace account link. Try again.";
            return;
        }
        linkMessage.textContent = action === "cancel"
            ? "The pending link was canceled."
            : "The workspace account was unlinked.";
        await loadLinks();
    }
    catch {
        linkMessage.textContent = "Could not update the workspace account link. Try again.";
    }
}
function show(data) {
    form.hidden = true;
    message.textContent = "";
    name.textContent = data.member.name;
    organization.textContent = data.organization.name;
    memberLogin.textContent = data.member.login;
    role.textContent = data.member.role;
    state.textContent = data.member.state;
    joined.textContent = data.member.joined
        ? new Date(data.member.joined * 1000).toLocaleDateString()
        : "";
    view.hidden = false;
    password.value = "";
    if (linkList)
        void loadLinks();
}
function signedOut(text = "") {
    view.hidden = true;
    form.hidden = false;
    password.value = "";
    linkList?.replaceChildren();
    if (linkMessage)
        linkMessage.textContent = "";
    message.textContent = text;
}
async function current() {
    const response = await fetch("/api/organization/me", { cache: "no-store" });
    if (response.ok) {
        show(await response.json());
    }
    else {
        signedOut(response.status === 401 ? "" : "Organization sign-in is unavailable right now.");
    }
}
form.onsubmit = async (event) => {
    event.preventDefault();
    const signInName = login.value.trim().toLowerCase();
    if (!signInName || !password.value) {
        message.textContent = "Enter your sign-in name and password.";
        return;
    }
    button.disabled = true;
    message.textContent = "Signing in…";
    try {
        const response = await fetch("/api/organization/session", {
            method: "POST",
            headers: { "Content-Type": "application/json", ...mutationHeaders },
            body: JSON.stringify({ login: signInName, password: password.value }),
        });
        if (response.status === 429) {
            message.textContent = "Too many attempts. Wait a few minutes and try again.";
            return;
        }
        if (response.status === 401) {
            message.textContent = "That sign-in name or password did not match an active organization member.";
            return;
        }
        if (!response.ok) {
            message.textContent = "Could not sign in to the organization.";
            return;
        }
        show(await response.json());
    }
    catch {
        message.textContent = "Could not sign in to the organization. Check your connection and try again.";
    }
    finally {
        button.disabled = false;
    }
};
signOut.onclick = async () => {
    signOut.disabled = true;
    try {
        const response = await fetch("/api/organization/session", {
            method: "DELETE",
            headers: mutationHeaders,
        });
        if (!response.ok && response.status !== 401) {
            message.textContent = "Could not sign out. Try again.";
            return;
        }
        signedOut("Signed out of the organization.");
    }
    catch {
        message.textContent = "Could not sign out. Check your connection and try again.";
    }
    finally {
        signOut.disabled = false;
    }
};
void current();
export {};
