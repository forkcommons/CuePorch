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
    const versionBadge = document.getElementById("version");
    if (versionBadge && data.version) {
        versionBadge.textContent = "v" + data.version;
    }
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
const organizationRoster = document.getElementById("organizationRoster");
const organizationPropagateWorkspace = document.getElementById("organizationPropagateWorkspace");
const organizationWorkspaceAccountsSection = document.getElementById("organizationWorkspaceAccountsSection");
const organizationWorkspaceAccounts = document.getElementById("organizationWorkspaceAccounts");
const organizationPolicy = document.getElementById("organizationPolicy");
const organizationPolicyEnabled = document.getElementById("organizationPolicyEnabled");
const organizationPolicyStatus = document.getElementById("organizationPolicyStatus");
const organizationPolicyStates = document.getElementById("organizationPolicyStates");
const organizationPolicyForm = document.querySelector("#organizationPolicyForm");
const organizationMembers = document.getElementById("organizationMembers");
const organizationInvitation = document.getElementById("organizationInvitation");
const organizationInvitationHelp = document.getElementById("organizationInvitationHelp");
const organizationInvitationLabel = document.getElementById("organizationInvitationLabel");
const organizationInvitationLink = document.getElementById("organizationInvitationLink");
const copyOrganizationInvitation = document.getElementById("copyOrganizationInvitation");
const inviteOrganizationMember = document.querySelector("#inviteOrganizationMember");
const organizationHistory = document.getElementById("organizationHistory");
const organizationEvents = document.getElementById("organizationEvents");
const organizationAccess = document.getElementById("organizationAccess");
const organizationAccessHelp = document.getElementById("organizationAccessHelp");
const proposeOrganizationAccess = document.querySelector("#proposeOrganizationAccess");
const organizationAccessMember = document.querySelector("#organizationAccessMember");
const organizationAccessWorkspace = document.querySelector("#organizationAccessWorkspace");
const organizationAccessList = document.getElementById("organizationAccessList");
const organizationAccessStatus = document.getElementById("organizationAccessStatus");
const organizationAccessInvitation = document.getElementById("organizationAccessInvitation");
const organizationAccessInvitationLink = document.getElementById("organizationAccessInvitationLink");
const copyOrganizationAccessInvitation = document.getElementById("copyOrganizationAccessInvitation");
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
function accessRoleLabel(role) {
    if (role === "viewer")
        return "Viewer";
    if (role === "contributor")
        return "Contributor";
    if (role === "contributor_plus")
        return "Contributor Plus";
    return role;
}
function accessStateLabel(state) {
    if (state === "proposed")
        return "awaiting workspace owner";
    if (state === "invited")
        return "workspace invitation created";
    if (state === "declined")
        return "declined by workspace owner";
    if (state === "canceled")
        return "canceled by organization owner";
    return state;
}
function showOrganizationAccessInvitation(path) {
    organizationAccessInvitationLink.value = path.startsWith("http")
        ? path
        : location.origin + path;
    organizationAccessInvitation.hidden = false;
    organizationAccessInvitationLink.focus();
    organizationAccessInvitationLink.select();
}
async function cancelOrganizationAccess(request) {
    organizationAccessStatus.textContent = "Canceling access request...";
    try {
        const response = await fetch("/desktop/api/organization/access/" + request.id + "/cancel", { method: "POST", headers: ownerHeaders() });
        if (!response.ok) {
            organizationAccessStatus.textContent = await organizationError(response, "Could not cancel this access request.");
            return;
        }
        organizationAccessStatus.textContent = "Access request canceled.";
        await refreshOrganization();
    }
    catch {
        organizationAccessStatus.textContent = "Could not cancel this access request. Try again.";
    }
}
async function declineOrganizationAccess(request) {
    organizationAccessStatus.textContent = "Declining access request...";
    try {
        const response = await fetch("/desktop/api/organization/access/" + request.id + "/decline", { method: "POST", headers: ownerHeaders() });
        if (!response.ok) {
            organizationAccessStatus.textContent = await organizationError(response, "Could not decline this access request.");
            return;
        }
        organizationAccessStatus.textContent = "Access request declined. No workspace account was created.";
        await refreshOrganization();
    }
    catch {
        organizationAccessStatus.textContent = "Could not decline this access request. Try again.";
    }
}
async function approveOrganizationAccess(request, email) {
    const operator = sessionStorage.getItem("cueporchOperator") || "";
    if (!operator) {
        organizationAccessStatus.textContent = "Open CuePorch from the application shortcut to sign in.";
        return;
    }
    organizationAccessStatus.textContent = "Creating the workspace invitation...";
    try {
        const invitationResponse = await fetch("/api/team/invitations", {
            method: "POST",
            headers: {
                Authorization: "Bearer " + operator,
                "X-CuePorch-Team": "1",
                "Content-Type": "application/json",
            },
            body: JSON.stringify({ email, role: request.role }),
        });
        if (!invitationResponse.ok) {
            organizationAccessStatus.textContent = await organizationError(invitationResponse, "Could not create the workspace invitation.");
            return;
        }
        const invitation = await invitationResponse.json();
        organizationAccessStatus.textContent = "Recording workspace-owner approval...";
        const approvalResponse = await fetch("/desktop/api/organization/access/" + request.id + "/approve", {
            method: "POST",
            headers: { ...ownerHeaders(), "Content-Type": "application/json" },
            body: JSON.stringify({ invitation: invitation.id }),
        });
        if (!approvalResponse.ok) {
            showOrganizationAccessInvitation(invitation.path);
            organizationAccessStatus.textContent = await organizationError(approvalResponse, "The workspace invitation was created, but the organization request was not updated.");
            return;
        }
        organizationAccessStatus.textContent =
            "Access approved. A normal workspace invitation was created; no existing account or session was changed.";
        await refreshOrganization();
        showOrganizationAccessInvitation(invitation.path);
    }
    catch {
        organizationAccessStatus.textContent = "Could not complete workspace approval. Try again.";
    }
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
function memberStateLabel(member) {
    if (member.state === "invited")
        return "invitation pending";
    if (member.state === "suspended")
        return member.role === "owner" ? "owner, suspended" : "suspended";
    if (member.state === "active") {
        const role = member.role === "owner" ? "owner" : "member";
        return role + (member.sign_in_ready ? ", organization sign-in ready" : ", organization sign-in not set up");
    }
    return member.state;
}
const workspaceRoleLabels = {
    admin: "Administrator",
    contributor_plus: "Contributor Plus",
    contributor: "Contributor",
    viewer: "Viewer",
};
function propagationSummary(results) {
    if (!results)
        return "";
    const updated = results.filter(item => item.status === "updated").length;
    const skipped = results.length - updated;
    return ` Linked workspace accounts updated: ${updated}${skipped ? `; skipped: ${skipped}` : ""}.`;
}
async function responsePropagation(response, propagate) {
    if (!propagate)
        return undefined;
    try {
        const payload = await response.json();
        return payload.propagation;
    }
    catch {
        return undefined;
    }
}
async function saveOrganizationWorkspaceRole(account, role) {
    try {
        const response = await fetch("/desktop/api/organization/members/" + account.member + "/workspace-role", {
            method: "POST",
            headers: { ...ownerHeaders(), "Content-Type": "application/json" },
            body: JSON.stringify({ workspace: account.workspace, role }),
        });
        if (!response.ok) {
            message.textContent = await organizationError(response, "Could not change this workspace role.");
            return;
        }
        message.textContent = "Workspace role saved.";
        await refreshOrganization();
    }
    catch {
        message.textContent = "Could not change this workspace role. Try again.";
    }
}
function showOrganizationInvitation(url, purpose = "claim") {
    if (purpose === "reset") {
        organizationInvitationHelp.textContent = "Copy this single-use organization sign-in reset link. It expires in seven days and stops working when it is used, replaced or canceled. It opens only in a browser on this computer. It resets one active member's organization credential. Current organization sessions stay signed in until the link is redeemed; redeeming it ends all of that member's organization sessions. It does not create, link or change a workspace account, role, session or file.";
        organizationInvitationLabel.textContent = "Organization sign-in reset link";
    }
    else if (purpose === "credential") {
        organizationInvitationHelp.textContent = "Copy this single-use organization sign-in setup link. It expires in seven days and stops working when it is used, replaced or canceled. It opens only in a browser on this computer. It sets a separate organization sign-in and does not create or change a workspace account.";
        organizationInvitationLabel.textContent = "Organization sign-in setup link";
    }
    else {
        organizationInvitationHelp.textContent = "Copy this single-use invitation. It expires in seven days and stops working when it is used, replaced or canceled. It opens only in a browser on this computer; it is not an invitation another person can use on a different device.";
        organizationInvitationLabel.textContent = "Invitation link";
    }
    organizationInvitationLink.value = url;
    organizationInvitation.hidden = false;
    organizationInvitationLink.focus();
    organizationInvitationLink.select();
}
async function cancelOrganizationInvitation(member) {
    try {
        const response = await fetch("/desktop/api/organization/members/" + member.id, {
            method: "DELETE", headers: ownerHeaders(),
        });
        if (!response.ok) {
            message.textContent = await organizationError(response, "Could not cancel this invitation.");
            return;
        }
        message.textContent = "Invitation canceled.";
        await refreshOrganization();
    }
    catch {
        message.textContent = "Could not cancel this invitation. Try again.";
    }
}
async function resendOrganizationInvitation(member) {
    try {
        const response = await fetch("/desktop/api/organization/members/" + member.id + "/invite", {
            method: "POST", headers: ownerHeaders(),
        });
        if (!response.ok) {
            message.textContent = await organizationError(response, "Could not replace this invitation.");
            return;
        }
        const data = await response.json();
        message.textContent = "New single-use invitation for this device created. The older link no longer works.";
        await refreshOrganization();
        showOrganizationInvitation(data.url);
    }
    catch {
        message.textContent = "Could not replace this invitation. Try again.";
    }
}
async function issueOrganizationSignIn(member) {
    try {
        const response = await fetch("/desktop/api/organization/members/" + member.id + "/sign-in", {
            method: "POST", headers: ownerHeaders(),
        });
        if (!response.ok) {
            message.textContent = await organizationError(response, "Could not create this organization sign-in link.");
            return;
        }
        const data = await response.json();
        message.textContent = "Single-use organization sign-in setup link created for this device.";
        await refreshOrganization();
        showOrganizationInvitation(data.url, "credential");
    }
    catch {
        message.textContent = "Could not create this organization sign-in link. Try again.";
    }
}
async function resetOrganizationSignIn(member) {
    try {
        const response = await fetch("/desktop/api/organization/members/" + member.id + "/sign-in/reset", { method: "POST", headers: ownerHeaders() });
        if (!response.ok) {
            message.textContent = await organizationError(response, "Could not create this organization sign-in reset link.");
            return;
        }
        const data = await response.json();
        message.textContent = "Single-use organization sign-in reset link created for this device. Current organization sessions stay signed in until the member redeems it; redeeming it ends all of that member's organization sessions.";
        await refreshOrganization();
        showOrganizationInvitation(data.url, "reset");
    }
    catch {
        message.textContent = "Could not create this organization sign-in reset link. Try again.";
    }
}
async function cancelOrganizationReset(member) {
    try {
        const response = await fetch("/desktop/api/organization/members/" + member.id + "/sign-in/reset", { method: "DELETE", headers: ownerHeaders() });
        if (!response.ok) {
            message.textContent = await organizationError(response, "Could not cancel this reset link.");
            return;
        }
        message.textContent = "Reset link canceled. The older link no longer works.";
        await refreshOrganization();
    }
    catch {
        message.textContent = "Could not cancel this reset link. Try again.";
    }
}
async function removeOrganizationMember(member) {
    const propagate = organizationPropagateWorkspace.checked;
    try {
        const response = await fetch("/desktop/api/organization/members/" + member.id, {
            method: "DELETE",
            headers: propagate ? { ...ownerHeaders(), "Content-Type": "application/json" } : ownerHeaders(),
            ...(propagate ? { body: JSON.stringify({ propagate: true }) } : {}),
        });
        if (!response.ok) {
            message.textContent = await organizationError(response, "Could not remove this member.");
            return;
        }
        const results = await responsePropagation(response, propagate);
        message.textContent = propagate
            ? "Member removed from the roster." + propagationSummary(results)
            : "Member removed from the roster. Their workspace accounts and work are unchanged.";
        await refreshOrganization();
    }
    catch {
        message.textContent = "Could not remove this member. Try again.";
    }
}
async function setOrganizationMemberState(member, action) {
    const propagate = organizationPropagateWorkspace.checked;
    try {
        const response = await fetch("/desktop/api/organization/members/" + member.id + "/" + action, {
            method: "POST",
            headers: propagate ? { ...ownerHeaders(), "Content-Type": "application/json" } : ownerHeaders(),
            ...(propagate ? { body: JSON.stringify({ propagate: true }) } : {}),
        });
        if (!response.ok) {
            message.textContent = await organizationError(response, action === "suspend" ? "Could not suspend this member." : "Could not reactivate this member.");
            return;
        }
        const results = await responsePropagation(response, propagate);
        const base = action === "suspend" ? "Member suspended." : "Member reactivated.";
        message.textContent = propagate ? base + propagationSummary(results) : base;
        await refreshOrganization();
    }
    catch {
        message.textContent = "Could not update this member. Try again.";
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
    organizationInvitation.hidden = true;
    if (!data.organization) {
        organizationNoOrganization.hidden = false;
        organizationNoOrganization.textContent = data.can_create
            ? "No local organization has been created."
            : "No local organization is available. Create one from the primary workspace.";
        organizationReady.hidden = true;
        organizationRoster.hidden = true;
        organizationWorkspaceAccountsSection.hidden = true;
        organizationAccess.hidden = true;
        createOrganization.hidden = !data.can_create;
        return;
    }
    organizationNoOrganization.hidden = true;
    createOrganization.hidden = true;
    organizationReady.hidden = false;
    organizationAccess.hidden = false;
    organizationName.textContent = data.organization.name;
    organizationCurrent.textContent = data.identity_missing
        ? "This workspace's identity file is missing. Restore workspace.json from a backup."
        : data.current.enrolled
            ? "This workspace is enrolled."
            : "This workspace is not enrolled.";
    enrollOrganization.hidden = !data.current.can_enroll;
    leaveOrganization.hidden = !data.current.can_unenroll;
    organizationPolicy.hidden = !data.owner_view || !data.policy;
    organizationPolicyStates.replaceChildren();
    if (data.policy) {
        organizationPolicyEnabled.checked = data.policy.enabled;
        organizationPolicyStatus.textContent = data.policy.enabled
            ? "Published. Each workspace Owner must accept this revision before it affects new sharing choices."
            : "No organization sharing policy is published.";
        for (const [workspace, state] of Object.entries(data.policy.states || {})) {
            const entry = data.workspaces.find(row => row.workspace === workspace);
            const item = document.createElement("li");
            item.textContent = (entry?.name || "Workspace") + ": " + state;
            organizationPolicyStates.append(item);
        }
    }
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
    organizationRoster.hidden = !data.owner_view;
    organizationMembers.replaceChildren();
    for (const member of data.members) {
        const item = document.createElement("li");
        const label = document.createElement("span");
        label.textContent = member.name + " (" + memberStateLabel(member) + ")";
        item.append(label);
        if (member.state === "active" && !member.sign_in_ready) {
            const setup = document.createElement("button");
            setup.type = "button";
            setup.textContent = "Set up organization sign-in";
            setup.onclick = () => issueOrganizationSignIn(member);
            item.append(" ", setup);
        }
        if (member.role !== "owner") {
            if (member.state === "invited") {
                const resend = document.createElement("button");
                resend.type = "button";
                resend.textContent = "Replace link";
                resend.onclick = () => resendOrganizationInvitation(member);
                const cancel = document.createElement("button");
                cancel.type = "button";
                cancel.textContent = "Cancel invitation";
                cancel.onclick = () => cancelOrganizationInvitation(member);
                item.append(" ", resend, " ", cancel);
            }
            else if (member.state === "active") {
                if (member.sign_in_ready) {
                    const reset = document.createElement("button");
                    reset.type = "button";
                    reset.textContent = "Reset organization sign-in";
                    reset.onclick = () => resetOrganizationSignIn(member);
                    item.append(" ", reset);
                    if (member.reset_pending) {
                        const cancel = document.createElement("button");
                        cancel.type = "button";
                        cancel.textContent = "Cancel reset link";
                        cancel.onclick = () => cancelOrganizationReset(member);
                        item.append(" ", cancel);
                    }
                }
                const suspend = document.createElement("button");
                suspend.type = "button";
                suspend.textContent = "Suspend";
                suspend.onclick = () => setOrganizationMemberState(member, "suspend");
                item.append(" ", suspend);
            }
            else if (member.state === "suspended") {
                const reactivate = document.createElement("button");
                reactivate.type = "button";
                reactivate.textContent = "Reactivate";
                reactivate.onclick = () => setOrganizationMemberState(member, "reactivate");
                item.append(" ", reactivate);
            }
            if (member.state !== "invited") {
                const remove = document.createElement("button");
                remove.type = "button";
                remove.textContent = "Remove";
                remove.onclick = () => removeOrganizationMember(member);
                item.append(" ", remove);
            }
        }
        organizationMembers.append(item);
    }
    organizationWorkspaceAccountsSection.hidden = !data.owner_view;
    organizationWorkspaceAccounts.replaceChildren();
    if (data.owner_view) {
        const accounts = data.workspace_accounts || [];
        if (!accounts.length) {
            const item = document.createElement("li");
            item.textContent = "No linked workspace accounts.";
            organizationWorkspaceAccounts.append(item);
        }
        for (const account of accounts) {
            const item = document.createElement("li");
            const name = account.account_name || account.account_email || account.account;
            const role = account.role === "owner"
                ? "Owner"
                : account.role
                    ? workspaceRoleLabels[account.role] || account.role
                    : account.state;
            const label = document.createElement("span");
            label.textContent = `${name} · ${account.member_name} · ${account.workspace_name} · ${role}` +
                (account.suspended ? " · suspended" : "");
            item.append(label);
            if (account.available && account.role && account.role !== "owner") {
                const select = document.createElement("select");
                select.setAttribute("aria-label", `Workspace role for ${name} in ${account.workspace_name}`);
                for (const [value, text] of Object.entries(workspaceRoleLabels)) {
                    select.append(new Option(text, value));
                }
                select.value = account.role;
                const save = document.createElement("button");
                save.type = "button";
                save.textContent = "Save workspace role";
                save.onclick = () => void saveOrganizationWorkspaceRole(account, select.value);
                item.append(" ", select, " ", save);
            }
            organizationWorkspaceAccounts.append(item);
        }
    }
    organizationAccessHelp.textContent = data.owner_view
        ? "Propose member access for an active member. The destination workspace owner must approve it by creating a normal workspace invitation. The organization does not create, link or change workspace accounts, and it cannot propose administrator or owner access."
        : "A member of the organization asked for access to this workspace. Approving creates a normal workspace invitation; it does not link or change an existing account.";
    proposeOrganizationAccess.hidden = !data.owner_view;
    organizationAccessMember.replaceChildren();
    const memberChoices = data.members.filter(member => member.role === "member" && member.state === "active");
    organizationAccessMember.append(new Option(memberChoices.length ? "Choose a member" : "No active members", ""));
    for (const member of memberChoices) {
        organizationAccessMember.append(new Option(member.name, member.id));
    }
    organizationAccessWorkspace.replaceChildren();
    const workspaceChoices = data.workspaces.filter(entry => entry.state === "active");
    organizationAccessWorkspace.append(new Option(workspaceChoices.length ? "Choose a workspace" : "No enrolled workspaces", ""));
    for (const entry of workspaceChoices) {
        organizationAccessWorkspace.append(new Option(entry.name, entry.workspace));
    }
    proposeOrganizationAccess.querySelector("button").disabled =
        !memberChoices.length || !workspaceChoices.length;
    organizationAccessList.replaceChildren();
    if (!data.access.length) {
        const item = document.createElement("li");
        item.textContent = data.owner_view
            ? "No access requests."
            : "No access requests for this workspace.";
        organizationAccessList.append(item);
    }
    for (const request of data.access) {
        const item = document.createElement("li");
        item.dataset.accessId = request.id;
        const label = document.createElement("span");
        label.textContent =
            request.member_name + " → " + request.workspace_name + " · " +
                accessRoleLabel(request.role) + " · " + accessStateLabel(request.state);
        item.append(label);
        if (data.owner_view && request.state === "proposed") {
            const cancel = document.createElement("button");
            cancel.type = "button";
            cancel.textContent = "Cancel request";
            cancel.onclick = () => cancelOrganizationAccess(request);
            item.append(" ", cancel);
        }
        if (request.workspace === data.current.workspace && request.state === "proposed") {
            const form = document.createElement("form");
            form.setAttribute("aria-label", "Approve workspace access");
            const emailLabel = document.createElement("label");
            emailLabel.textContent = "Workspace invitation email";
            const email = document.createElement("input");
            email.type = "email";
            email.name = "email";
            email.required = true;
            email.maxLength = 254;
            email.autocomplete = "email";
            emailLabel.append(email);
            const note = document.createElement("p");
            note.textContent =
                "Use the email the member asks you to use. The organization roster does not verify it, and this invitation is not proof that the recipient is the selected member.";
            const approve = document.createElement("button");
            approve.textContent = "Approve and create invitation";
            const decline = document.createElement("button");
            decline.type = "button";
            decline.textContent = "Decline";
            decline.onclick = () => declineOrganizationAccess(request);
            form.append(emailLabel, note, approve, " ", decline);
            form.onsubmit = async (event) => {
                event.preventDefault();
                const address = String(new FormData(form).get("email") || "").trim();
                if (!address) {
                    organizationAccessStatus.textContent = "Enter the workspace invitation email.";
                    return;
                }
                approve.disabled = decline.disabled = true;
                try {
                    await approveOrganizationAccess(request, address);
                }
                finally {
                    approve.disabled = decline.disabled = false;
                }
            };
            item.append(form);
        }
        organizationAccessList.append(item);
    }
    organizationEvents.replaceChildren();
    for (const event of data.events) {
        const item = document.createElement("li");
        const action = event.action === "workspace_enrolled"
            ? "Enrolled"
            : event.action === "workspace_unenrolled"
                ? "Removed from directory"
                : event.action === "member_invited"
                    ? "Invited member"
                    : event.action === "invitation_resent"
                        ? "Replaced invitation"
                        : event.action === "invitation_claimed"
                            ? "Member joined"
                            : event.action === "member_suspended"
                                ? "Suspended member"
                                : event.action === "member_reactivated"
                                    ? "Reactivated member"
                                    : event.action === "member_removed"
                                        ? "Removed member"
                                        : event.action === "workspace_member_suspended"
                                            ? "Suspended linked workspace account"
                                            : event.action === "workspace_member_reactivated"
                                                ? "Reactivated linked workspace account"
                                                : event.action === "workspace_member_removed"
                                                    ? "Removed linked workspace account"
                                                    : event.action === "workspace_propagation_skipped"
                                                        ? "Skipped linked workspace account"
                                                        : event.action === "workspace_role_changed"
                                                            ? "Changed linked workspace role"
                                                            : event.action === "owner_registered"
                                                                ? "Registered owner"
                                                                : event.action === "access_proposed"
                                                                    ? "Proposed workspace access"
                                                                    : event.action === "access_invited"
                                                                        ? "Workspace invitation created"
                                                                        : event.action === "access_declined"
                                                                            ? "Workspace access declined"
                                                                            : event.action === "access_canceled"
                                                                                ? "Workspace access request canceled"
                                                                                : event.action === "policy_published"
                                                                                    ? "Published sharing policy"
                                                                                    : event.action === "policy_withdrawn"
                                                                                        ? "Withdrew sharing policy"
                                                                                        : event.action === "policy_accepted"
                                                                                            ? "Workspace accepted policy"
                                                                                            : event.action === "policy_declined"
                                                                                                ? "Workspace declined policy"
                                                                                                : event.action === "sign_in_setup_issued"
                                                                                                    ? "Created sign-in setup link"
                                                                                                    : event.action === "sign_in_setup"
                                                                                                        ? "Set up organization sign-in"
                                                                                                        : event.action === "sign_in_reset_issued"
                                                                                                            ? "Created sign-in reset link"
                                                                                                            : event.action === "sign_in_reset"
                                                                                                                ? "Reset organization sign-in"
                                                                                                                : event.action === "sign_in_reset_canceled"
                                                                                                                    ? "Canceled sign-in reset link"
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
organizationPolicyForm.onsubmit = async (event) => {
    event.preventDefault();
    const button = organizationPolicyForm.querySelector("button");
    button.disabled = true;
    try {
        const response = await fetch("/desktop/api/organization/policy", {
            method: "POST",
            headers: { ...ownerHeaders(), "Content-Type": "application/json" },
            body: JSON.stringify({
                enabled: organizationPolicyEnabled.checked,
                revision: organizationState?.policy?.revision || "",
            }),
        });
        if (!response.ok) {
            message.textContent = await organizationError(response, "Could not save the organization sharing policy.");
            return;
        }
        message.textContent = organizationPolicyEnabled.checked
            ? "Organization sharing policy published. Workspace Owners must accept it."
            : "Organization sharing policy withdrawn.";
        await refreshOrganization();
    }
    catch {
        message.textContent = "Could not save the organization sharing policy. Try again.";
    }
    finally {
        button.disabled = false;
    }
};
inviteOrganizationMember.onsubmit = async (event) => {
    event.preventDefault();
    const name = String(new FormData(inviteOrganizationMember).get("member") || "").trim();
    const button = inviteOrganizationMember.querySelector("button");
    button.disabled = true;
    try {
        const response = await fetch("/desktop/api/organization/members", {
            method: "POST",
            headers: { ...ownerHeaders(), "Content-Type": "application/json" },
            body: JSON.stringify({ name }),
        });
        if (!response.ok) {
            message.textContent = await organizationError(response, "Could not invite this member.");
            return;
        }
        const data = await response.json();
        inviteOrganizationMember.reset();
        message.textContent = "Invitation created for this device. It can be used once and expires in seven days.";
        await refreshOrganization();
        showOrganizationInvitation(data.url);
    }
    catch {
        message.textContent = "Could not invite this member. Try again.";
    }
    finally {
        button.disabled = false;
    }
};
proposeOrganizationAccess.onsubmit = async (event) => {
    event.preventDefault();
    const form = new FormData(proposeOrganizationAccess);
    const member = String(form.get("member") || "");
    const workspace = String(form.get("workspace") || "");
    const role = String(form.get("role") || "");
    if (!member || !workspace || !role) {
        organizationAccessStatus.textContent = "Choose a member, workspace and role.";
        return;
    }
    const button = proposeOrganizationAccess.querySelector("button");
    button.disabled = true;
    organizationAccessStatus.textContent = "Sending access request...";
    try {
        const response = await fetch("/desktop/api/organization/access", {
            method: "POST",
            headers: { ...ownerHeaders(), "Content-Type": "application/json" },
            body: JSON.stringify({ member, workspace, role }),
        });
        if (!response.ok) {
            organizationAccessStatus.textContent = await organizationError(response, "Could not propose workspace access.");
            return;
        }
        organizationAccessStatus.textContent =
            "Access request sent to the destination workspace owner.";
        proposeOrganizationAccess.reset();
        await refreshOrganization();
    }
    catch {
        organizationAccessStatus.textContent = "Could not propose workspace access. Try again.";
    }
    finally {
        button.disabled =
            organizationAccessMember.options.length < 2 ||
                organizationAccessWorkspace.options.length < 2;
    }
};
copyOrganizationInvitation.onclick = async () => {
    const value = organizationInvitationLink.value;
    if (!value)
        return;
    try {
        await navigator.clipboard.writeText(value);
        message.textContent = "Invitation link copied.";
    }
    catch {
        organizationInvitationLink.select();
        message.textContent = "Copy the selected invitation link.";
    }
};
copyOrganizationAccessInvitation.onclick = async () => {
    const value = organizationAccessInvitationLink.value;
    if (!value)
        return;
    try {
        await navigator.clipboard.writeText(value);
        organizationAccessStatus.textContent = "Workspace invitation link copied.";
    }
    catch {
        organizationAccessInvitationLink.select();
        organizationAccessStatus.textContent = "Copy the selected workspace invitation link.";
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
const downloadDiagnostics = document.getElementById("downloadDiagnostics");
if (downloadDiagnostics) {
    downloadDiagnostics.onclick = async () => {
        const response = await fetch("/desktop/api/diagnostics", { headers });
        if (!response.ok) {
            message.textContent = "Could not load diagnostics.";
            return;
        }
        const blob = new Blob([await response.text()], { type: "application/json" });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.href = url;
        link.download = "cueporch-diagnostics.json";
        document.body.appendChild(link);
        link.click();
        link.remove();
        URL.revokeObjectURL(url);
    };
}
void refresh().then(async () => {
    await showWorkspaces();
    await refreshOrganization();
});
export {};
