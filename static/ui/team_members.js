import { setupVimeoRoster } from "./team_roster_migration.js";
import { refreshTeamNavigation } from "./operator_navigation.js";
import { requestSignInCode, resetSignInCode, signInValues } from "./sign_in_factor.js";
import { checked, roleLabels, sessionMarker, teamRequest } from "./team_api.js";
const WORK_CAPABILITIES = ["upload", "details", "media", "publish", "live", "comment"];
const FOLDER_CAPABILITIES = [...WORK_CAPABILITIES, "folders"];
const CAPABILITY_LABELS = {
    upload: "Upload videos",
    details: "Edit video details",
    media: "Edit media, timeline and versions",
    publish: "Publish, schedule and change sharing",
    live: "Produce live events",
    comment: "Comment and moderate",
    folders: "Manage folders and subfolders",
};
const signInGate = document.querySelector("#teamMembersSignInGate");
const ownerSignIn = document.querySelector("#teamOwnerSignIn");
const access = document.querySelector("#teamManagementAccess");
const credential = access.querySelector("input");
let managerSession = access.hasAttribute("data-manager-session");
const authorization = () => credential.value || (managerSession ? sessionMarker : "");
const management = document.querySelector("#teamManagement");
const status = document.querySelector("#teamMembersStatus");
const invite = document.querySelector("#teamInvite");
const emailInvite = invite.querySelector("[name=send_email]");
const invitationBox = document.querySelector("#teamInvitationLink");
const invitationLink = invitationBox.querySelector("input");
const invitationResults = document.querySelector("#teamInvitationResults");
const groupInvitationLinks = new Map();
const invitations = document.querySelector("#teamInvitations");
const reminderPolicy = document.querySelector("#teamInvitationReminderPolicy");
const automaticReminders = reminderPolicy?.querySelector("[name=enabled]");
const members = document.querySelector("#teamMemberList");
const sharing = document.querySelector("#teamShares");
const retained = document.querySelector("#teamRetainedLibrary");
const collect = document.querySelector("#collectTeamLibrary");
let retainedMember;
async function openRetainedLibrary(member, method = "GET") {
    const response = await call(`members/${member.id}/retained-library`, method);
    const result = await response.json();
    retainedMember = member;
    retained.querySelector("#teamRetainedTitle").textContent = `Retained My Library for ${member.name}`;
    retained.querySelector("#teamRetainedWorks").replaceChildren(...result.works.map(work => {
        const row = document.createElement("li");
        const link = document.createElement("a");
        link.textContent = work.title;
        link.href = "/operator/videos/" + encodeURIComponent(work.id);
        row.append(link, ` · ${work.folder ?? "Library root"}`);
        return row;
    }));
    retained.querySelector("#teamRetainedEmpty").hidden = result.works.length > 0;
    collect.disabled = !result.works.some(work => work.collectable);
    sharing.hidden = true;
    retained.hidden = false;
    if (method === "POST")
        return `Collected private uploads: ${result.collected}.`;
}
collect.onclick = () => {
    if (retainedMember) {
        const member = retainedMember;
        void task(() => openRetainedLibrary(member, "POST"));
    }
};
const shareWork = document.querySelector("#teamShareWork");
const workPermission = document.querySelector("#teamWorkPermission");
const workCapabilities = document.querySelector("#teamWorkCapabilities");
const shareButton = document.querySelector("#shareTeamVideo");
const shared = document.querySelector("#teamSharedVideos");
const folderTitle = document.querySelector("#teamFoldersTitle");
const shareFolder = document.querySelector("#teamShareFolder");
const folderPermission = document.querySelector("#teamFolderPermission");
const folderCapabilities = document.querySelector("#teamFolderCapabilities");
const shareFolderButton = document.querySelector("#shareTeamFolder");
const sharedFolders = document.querySelector("#teamSharedFolders");
const activity = document.querySelector("#teamMembershipActivity");
const groupSelector = document.querySelector("#teamGroup");
const groupForm = document.querySelector("#teamGroupForm");
const groupName = groupForm.querySelector("[name=name]");
const groupRole = groupForm.querySelector("[name=default_role]");
const groupMembers = document.querySelector("#teamGroupMembers");
const groupFolders = document.querySelector("#teamGroupFolders");
const deleteGroup = document.querySelector("#removeTeamGroup");
const date = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
let selected;
let working = false;
let names;
let groupOptions;
function call(path, method = "GET", body = {}) {
    return teamRequest(path, method, body, authorization()).then(checked);
}
async function task(action, success = "") {
    if (working)
        return;
    working = true;
    status.textContent = "";
    try {
        status.textContent = await action() ?? success;
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        working = false;
    }
}
function button(text, action) {
    const control = document.createElement("button");
    control.type = "button";
    control.textContent = text;
    control.onclick = action;
    return control;
}
function clearInvitation() {
    invitationLink.value = "";
    invitationBox.hidden = true;
    invitationResults.replaceChildren();
    invitationResults.hidden = true;
}
function permissionSelect(value, group = false, folder = false) {
    const select = document.createElement("select");
    if (group)
        select.add(new Option("No access", ""));
    select.add(new Option("Can view", "view"));
    select.add(new Option("Can comment", "comment"));
    select.add(new Option("Can edit", "edit"));
    if (group || folder)
        select.add(new Option("Can manage", "manage"));
    select.value = value;
    return select;
}
function defaultCapabilities(permission, folder = false) {
    if (permission === "manage")
        return folder ? [...FOLDER_CAPABILITIES] : [...WORK_CAPABILITIES];
    if (permission === "edit")
        return ["details", "publish", "comment"];
    if (permission === "comment")
        return ["comment"];
    return [];
}
function capabilityFieldset(names, selected, legendText, subject) {
    const group = document.createElement("fieldset");
    const legend = document.createElement("legend");
    legend.textContent = legendText;
    group.append(legend);
    for (const name of names) {
        const label = document.createElement("label");
        const input = document.createElement("input");
        input.type = "checkbox";
        input.name = name;
        input.value = name;
        input.checked = selected.includes(name);
        input.setAttribute("aria-label", `${CAPABILITY_LABELS[name]} for ${subject}`);
        label.append(input, " ", CAPABILITY_LABELS[name]);
        group.append(label);
    }
    return group;
}
function readCapabilities(container, names) {
    return names.filter(name => container.querySelector(`input[type=checkbox][name="${name}"]`)?.checked);
}
function setCapabilities(container, names, selected) {
    for (const name of names) {
        const input = container.querySelector(`input[type=checkbox][name="${name}"]`);
        if (input)
            input.checked = selected.includes(name);
    }
}
function shareRow(share, path, isFolder = false) {
    const row = document.createElement("li");
    const names = isFolder ? FOLDER_CAPABILITIES : WORK_CAPABILITIES;
    const permission = share.permission ?? "view";
    const select = permissionSelect(permission, false, isFolder);
    select.setAttribute("aria-label", `Permission for ${share.title}`);
    const capabilities = capabilityFieldset(names, share.capabilities?.length ? share.capabilities : defaultCapabilities(permission, isFolder), "Capabilities", share.title);
    select.onchange = () => setCapabilities(capabilities, names, defaultCapabilities(select.value, isFolder));
    row.append(`${share.title} `, select, capabilities, button("Save permission", () => void task(async () => {
        await call(path, "PUT", { permission: select.value, capabilities: readCapabilities(capabilities, names) });
        await loadShares();
    }, "Permission saved.")), button(`Revoke ${isFolder ? "folder " : ""}${share.title}`, () => void task(async () => {
        await call(path, "DELETE");
        await loadShares();
    }, isFolder ? "Folder access revoked." : "Video access revoked.")));
    return row;
}
async function loadShares() {
    if (!selected)
        return;
    const member = selected;
    const { works, folders } = await (await call(`members/${member.id}/works`)).json();
    sharing.querySelector("h3").textContent = `Videos shared with ${member.name}`;
    folderTitle.textContent = `Folders shared with ${member.name}`;
    sharing.hidden = false;
    shareWork.replaceChildren();
    shared.replaceChildren();
    for (const work of works) {
        if (work.shared) {
            shared.append(shareRow(work, `members/${member.id}/works/${work.id}`));
        }
        else
            shareWork.add(new Option(work.title, work.id));
    }
    shareButton.disabled = !shareWork.options.length;
    shareFolder.replaceChildren();
    sharedFolders.replaceChildren();
    for (const folder of folders) {
        if (folder.shared) {
            sharedFolders.append(shareRow(folder, `members/${member.id}/folders/${folder.id}`, true));
        }
        else
            shareFolder.add(new Option(folder.title, folder.id));
    }
    shareFolderButton.disabled = !shareFolder.options.length;
}
shareButton.onclick = () => void task(async () => {
    if (!selected || !shareWork.value)
        return;
    await call(`members/${selected.id}/works/${shareWork.value}`, "PUT", {
        permission: workPermission.value,
        capabilities: readCapabilities(workCapabilities, WORK_CAPABILITIES),
    });
    workPermission.value = "view";
    setCapabilities(workCapabilities, WORK_CAPABILITIES, defaultCapabilities("view"));
    await loadShares();
}, "Video shared.");
shareFolderButton.onclick = () => void task(async () => {
    if (!selected || !shareFolder.value)
        return;
    await call(`members/${selected.id}/folders/${shareFolder.value}`, "PUT", {
        permission: folderPermission.value,
        capabilities: readCapabilities(folderCapabilities, FOLDER_CAPABILITIES),
    });
    folderPermission.value = "view";
    setCapabilities(folderCapabilities, FOLDER_CAPABILITIES, defaultCapabilities("view", true));
    await loadShares();
}, "Folder shared.");
workPermission.onchange = () => setCapabilities(workCapabilities, WORK_CAPABILITIES, defaultCapabilities(workPermission.value));
folderPermission.onchange = () => setCapabilities(folderCapabilities, FOLDER_CAPABILITIES, defaultCapabilities(folderPermission.value, true));
function checkbox(name, value, label, selected, disabled = false) {
    const row = document.createElement("div");
    const caption = document.createElement("label");
    const input = document.createElement("input");
    input.type = "checkbox";
    input.name = name;
    input.value = value;
    input.checked = selected;
    input.disabled = disabled;
    caption.append(input, " ", label);
    row.append(caption);
    return row;
}
function selectedGroup() {
    return groupOptions.groups.find(group => group.id === groupSelector.value);
}
function showGroup() {
    const group = selectedGroup();
    groupName.value = group?.name ?? "";
    groupRole.value = group?.default_role ?? "";
    groupName.readOnly = Boolean(group?.managed && !group.workspace_managed);
    deleteGroup.disabled = !group || Boolean(group.managed);
    const management = document.querySelector("#teamGroupManagement");
    management.hidden = !group?.managed;
    management.textContent = group?.workspace_managed
        ? "A destination group grant controls membership. This workspace controls the group role and folder permissions."
        : "The identity provider manages this group’s name and membership. Set the group role and folder permissions here.";
    groupMembers.replaceChildren(...groupOptions.members.map(member => checkbox("members", member.id, `${member.name} · ${member.email}`, group?.members.includes(member.id) ?? false, group?.managed)));
    groupFolders.replaceChildren(...[...groupOptions.folders, ...(group?.unavailable_folders ?? [])].map(folder => {
        let value = "";
        if (group?.manage_folders.includes(folder.id))
            value = "manage";
        else if (group?.edit_folders.includes(folder.id))
            value = "edit";
        else if (group?.comment_folders.includes(folder.id))
            value = "comment";
        else if (group?.folders.includes(folder.id))
            value = "view";
        const select = permissionSelect(value, true);
        select.name = folder.id;
        select.setAttribute("aria-label", folder.title);
        const label = document.createElement("label");
        label.append(folder.title, " ", select);
        const capabilities = capabilityFieldset(FOLDER_CAPABILITIES, group?.folder_capabilities?.[folder.id] ?? defaultCapabilities(value, true), "Capabilities", folder.title);
        select.onchange = () => setCapabilities(capabilities, FOLDER_CAPABILITIES, defaultCapabilities(select.value, true));
        const row = document.createElement("div");
        row.dataset.groupFolder = folder.id;
        row.append(label, capabilities);
        return row;
    }));
}
async function loadGroups(id = groupSelector.value) {
    groupOptions = await (await call("groups")).json();
    groupSelector.replaceChildren(new Option("New group", ""), ...groupOptions.groups.map(group => new Option(group.name, group.id)));
    if (groupOptions.groups.some(group => group.id === id))
        groupSelector.value = id;
    showGroup();
}
groupSelector.onchange = showGroup;
document.querySelector("#reloadTeamGroups").onclick = () => void task(() => loadGroups());
groupForm.onsubmit = event => {
    event.preventDefault();
    void task(async () => {
        const group = selectedGroup();
        const form = new FormData(groupForm);
        const rows = Array.from(groupFolders.querySelectorAll("[data-group-folder]"));
        const folders = rows.map(row => row.querySelector("select")).filter(select => select.value);
        const groupFolderCapabilities = {};
        for (const row of rows) {
            const select = row.querySelector("select");
            if (!select.value)
                continue;
            groupFolderCapabilities[row.dataset.groupFolder] = readCapabilities(row, FOLDER_CAPABILITIES);
        }
        const body = {
            name: groupName.value, members: form.getAll("members"),
            folders: folders.filter(folder => folder.value).map(folder => folder.name),
            comment_folders: folders.filter(folder => folder.value === "comment").map(folder => folder.name),
            edit_folders: folders.filter(folder => folder.value === "edit").map(folder => folder.name),
            manage_folders: folders.filter(folder => folder.value === "manage").map(folder => folder.name),
            folder_capabilities: groupFolderCapabilities,
            revision: group?.revision,
            default_role: groupRole.value || null,
        };
        const { id } = await (await call(group ? `groups/${group.id}` : "groups", group ? "PUT" : "POST", body)).json();
        await loadGroups(id);
        if (activity.open)
            await loadActivity();
    }, "Group saved.");
};
deleteGroup.onclick = () => void task(async () => {
    const group = selectedGroup();
    if (!group)
        return;
    await call(`groups/${group.id}`, "DELETE", { revision: group.revision });
    await loadGroups("");
    if (activity.open)
        await loadActivity();
}, "Group deleted.");
async function loadActivity() {
    const { events } = await (await call("audit")).json();
    const list = activity.querySelector("ul");
    list.replaceChildren();
    for (const event of events) {
        const item = document.createElement("li");
        const action = event.action.replaceAll("_", " ");
        const actor = names.get(event.actor.replace(/^team:/, "")) || event.actor;
        const subject = event.action.startsWith("group_") ? event.detail || event.subject :
            names.get(event.subject) || event.subject;
        const detail = event.detail && !/^(video|folder|group)_/.test(event.action) ? ` (${event.detail})` : "";
        item.textContent = `${date.format(event.at * 1000)} · ${actor} · ${action} · ${subject}${detail}`;
        list.append(item);
    }
}
function memberInitials(name, email) {
    const source = (name || email || "?").trim();
    const parts = source.split(/[\s._-]+/).filter(Boolean);
    if (parts.length >= 2)
        return (parts[0][0] + parts[1][0]).toUpperCase();
    return source.slice(0, 2).toUpperCase();
}
function makeRolePill(role) {
    const pill = document.createElement("span");
    pill.className = `team-role-pill team-role-pill--${role}`;
    pill.textContent = roleLabels[role];
    return pill;
}
async function loadMembers() {
    const roster = await (await call("members")).json();
    document.querySelector("#teamOwnershipHelp").hidden = !roster.ownership.can_transfer;
    const settings = emailInvite ?
        await (await call("invitation-reminders")).json() : { enabled: false, eligible: [] };
    const reminderInvitations = new Set(settings.eligible);
    if (reminderPolicy && automaticReminders) {
        reminderPolicy.hidden = !roster.ownership.can_transfer;
        automaticReminders.checked = settings.enabled;
    }
    names = new Map([...roster.members.map(member => [member.id, member.name]),
        ...roster.invitations.map(pending => [pending.id, pending.email])]);
    invitations.replaceChildren();
    members.replaceChildren();
    for (const pending of roster.invitations) {
        const item = document.createElement("li");
        item.className = "team-invite-row-item";
        const valid = pending.expires * 1000 > Date.now();
        const identity = document.createElement("div");
        identity.className = "team-invite-identity";
        const meta = document.createElement("div");
        meta.className = "team-invite-meta";
        const emailLine = document.createElement("div");
        emailLine.className = "team-invite-email-line";
        const emailEl = document.createElement("span");
        emailEl.className = "team-invite-email";
        emailEl.textContent = pending.email;
        emailLine.append(emailEl, makeRolePill(pending.role));
        const expiry = document.createElement("span");
        expiry.className = "team-invite-expiry";
        expiry.textContent = `${valid ? "Expires " : "Expired "}${date.format(pending.expires * 1000)}`;
        meta.append(emailLine, expiry);
        identity.append(meta);
        const actions = document.createElement("div");
        actions.className = "team-invite-actions";
        actions.append(button("Replace link", () => void task(async () => {
            await createInvitation({ email: pending.email, role: pending.role });
        }, "New invitation link created.")), button("Cancel invitation", () => void task(async () => {
            await call(`invitations/${pending.id}`, "DELETE");
            clearInvitation();
            await loadMembers();
        }, "Invitation canceled.")));
        if (emailInvite)
            actions.append(button("Email replacement link", () => void task(() => createInvitation({ email: pending.email, role: pending.role, send_email: true }))));
        if (valid && reminderInvitations.has(pending.id)) {
            const reminder = button("Send reminder", () => void task(async () => {
                const { delivery } = await (await call(`invitations/${pending.id}/reminder`, "POST")).json();
                return delivery === "accepted" ? "The mail relay accepted the reminder." : "Reminder delivery failed.";
            }));
            reminder.setAttribute("aria-label", `Send reminder to ${pending.email}`);
            actions.append(reminder);
        }
        item.append(identity, actions);
        invitations.append(item);
    }
    for (const member of roster.members) {
        const item = document.createElement("li");
        item.className = "team-member-row";
        const effectiveRole = member.effective_role ?? member.role;
        const identity = document.createElement("div");
        identity.className = "team-member-identity";
        const avatar = document.createElement("span");
        avatar.className = "team-member-avatar";
        avatar.setAttribute("aria-hidden", "true");
        avatar.textContent = memberInitials(member.name, member.email);
        const meta = document.createElement("div");
        meta.className = "team-member-meta";
        const nameLine = document.createElement("div");
        nameLine.className = "team-member-name-line";
        const nameEl = document.createElement("span");
        nameEl.className = "team-member-name";
        nameEl.textContent = member.name;
        nameLine.append(nameEl, makeRolePill(effectiveRole));
        if (member.suspended) {
            const suspended = document.createElement("span");
            suspended.className = "team-status-pill team-status-pill--suspended";
            suspended.textContent = "Suspended";
            nameLine.append(suspended);
        }
        if (member.removed) {
            const removed = document.createElement("span");
            removed.className = "team-status-pill team-status-pill--removed";
            removed.textContent = "Access removed";
            nameLine.append(removed);
        }
        const emailEl = document.createElement("span");
        emailEl.className = "team-member-email";
        emailEl.textContent = member.email;
        meta.append(nameLine, emailEl);
        identity.append(avatar, meta);
        item.append(identity);
        const actions = document.createElement("div");
        actions.className = "team-member-actions";
        if (member.removed) {
            actions.append(button("Open retained My Library", () => void task(() => openRetainedLibrary(member))));
        }
        else if (member.role !== "owner") {
            const role = document.createElement("select");
            role.setAttribute("aria-label", `Role for ${member.name}`);
            for (const [value, label] of Object.entries(roleLabels))
                if (value !== "owner")
                    role.add(new Option(label, value));
            role.value = member.role;
            const override = document.createElement("input");
            override.type = "checkbox";
            override.checked = Boolean(member.role_override);
            const overrideLabel = document.createElement("label");
            overrideLabel.append(override, " Use this member's direct role");
            role.onchange = () => { override.checked = true; };
            actions.append(role, overrideLabel, button("Save role", () => void task(async () => {
                await call(`members/${member.id}`, "PUT", { role: role.value, role_override: override.checked });
                await loadMembers();
            }, "Member role saved.")), button("Manage media access", () => void task(async () => {
                selected = member;
                retained.hidden = true;
                await loadShares();
            })), button("Remove access", () => void task(async () => {
                await call(`members/${member.id}`, "DELETE");
                await loadMembers();
            }, "Team access removed.")));
            if (roster.ownership.can_transfer)
                actions.append(button(`Make ${member.name} owner`, () => void task(async () => {
                    await call(`owner/${member.id}`, "PUT", { previous: roster.ownership.owner });
                    await loadMembers();
                }, "Ownership updated.")));
        }
        if (actions.childNodes.length)
            item.append(actions);
        members.append(item);
    }
    if (!roster.members.some(member => member.id === selected?.id && !member.removed)) {
        selected = undefined;
        sharing.hidden = true;
    }
    if (retainedMember && !roster.members.some(member => member.id === retainedMember?.id && member.removed)) {
        retainedMember = undefined;
        retained.hidden = true;
    }
    await loadGroups();
    if (activity.open)
        await loadActivity();
    management.hidden = false;
    access.hidden = true;
    signInGate.hidden = true;
}
if (reminderPolicy && automaticReminders)
    reminderPolicy.onsubmit = event => {
        event.preventDefault();
        void task(async () => {
            const enabled = automaticReminders.checked;
            await call("invitation-reminders", "PUT", { enabled });
        }, "Reminder settings saved.");
    };
function downloadReport(selector, path, filename, message) {
    document.querySelector(selector).onclick = () => void task(async () => {
        const response = await call(path);
        const url = URL.createObjectURL(await response.blob());
        const link = document.createElement("a");
        link.href = url;
        link.download = filename;
        link.click();
        window.setTimeout(() => URL.revokeObjectURL(url), 1000);
        if (activity.open)
            await loadActivity();
    }, message);
}
downloadReport("#downloadTeamRoster", "roster.csv", "cueporch-team-roster.csv", "Roster downloaded.");
downloadReport("#downloadMediaActivity", "media-activity.csv", "cueporch-media-activity.csv", "Media activity downloaded.");
async function createInvitation(body) {
    const { path, url, delivery } = await (await call("invitations", "POST", body)).json();
    await loadMembers();
    invitationLink.value = new URL(url ?? path, location.origin).href;
    invitationBox.hidden = false;
    invitationResults.replaceChildren();
    invitationResults.hidden = true;
    if (delivery === "accepted")
        return "The mail relay accepted the invitation.";
    if (delivery === "failed")
        return "Email delivery failed. Copy the private link to share it.";
    return "Invitation link created.";
}
invite.onsubmit = event => {
    event.preventDefault();
    void task(async () => {
        const form = new FormData(invite);
        const addresses = String(form.get("email") ?? "").split(",");
        const fields = { ...Object.fromEntries(form), role: form.get("role"), send_email: emailInvite?.checked ?? false };
        if (addresses.length === 1) {
            const outcome = await createInvitation({ ...fields, email: addresses[0].trim() });
            invite.reset();
            return outcome;
        }
        const roster = await (await call("members")).json();
        const pending = new Map(roster.invitations.map(invitation => [invitation.email, invitation]));
        const listed = new Set(roster.members.map(member => member.email));
        for (const [email, link] of groupInvitationLinks) {
            const current = pending.get(email);
            if (current?.id !== link.id || current.expires * 1000 <= Date.now())
                groupInvitationLinks.delete(email);
        }
        clearInvitation();
        invitationResults.hidden = false;
        let retry = false;
        const emails = new Set(addresses.map(address => address.trim().toLowerCase()).filter(Boolean));
        for (const email of emails) {
            const item = document.createElement("li");
            item.append(email + " · ");
            invitationResults.append(item);
            const existing = pending.get(email);
            if (listed.has(email)) {
                item.append("Already in the team roster.");
                continue;
            }
            if (existing && existing.expires * 1000 <= Date.now()) {
                item.append("Invitation expired. Replace its link under Pending invitations.");
                continue;
            }
            try {
                let result = groupInvitationLinks.get(email);
                if (existing && (!result || existing.role !== fields.role)) {
                    item.append(`Already pending as ${roleLabels[existing.role]}.`);
                    continue;
                }
                if (!result) {
                    result = await (await call("invitations", "POST", { ...fields, email, only_if_unlisted: true })).json();
                    groupInvitationLinks.set(email, result);
                }
                const link = document.createElement("input");
                link.readOnly = true;
                link.value = new URL(result.url ?? result.path, location.origin).href;
                link.setAttribute("aria-label", `Private invitation link for ${email}`);
                item.append(link, button(`Copy link for ${email}`, () => void task(async () => {
                    link.select();
                    await navigator.clipboard.writeText(link.value);
                }, "Invitation link copied.")));
                if (result.delivery === "accepted")
                    item.append(" · Mail relay accepted.");
                if (result.delivery === "failed")
                    item.append(" · Email delivery failed. Copy the private link.");
            }
            catch (error) {
                retry = true;
                item.append(error instanceof Error ? error.message : String(error));
            }
        }
        await loadMembers();
        if (!retry)
            invite.reset();
        return retry ? "Some invitations could not be created. Submit again to retry." : "Invitations processed.";
    });
};
invitationBox.querySelector("button").onclick = () => void task(async () => {
    invitationLink.select();
    await navigator.clipboard.writeText(invitationLink.value);
}, "Invitation link copied.");
activity.ontoggle = () => { if (activity.open)
    void task(loadActivity); };
ownerSignIn.querySelector("input[type=email]").oninput = () => resetSignInCode(ownerSignIn);
ownerSignIn.onsubmit = event => {
    event.preventDefault();
    void task(async () => {
        const response = await teamRequest("session", "POST", signInValues(ownerSignIn, event.submitter));
        if (response.status === 428)
            return requestSignInCode(ownerSignIn, status, await response.json());
        await checked(response);
        const member = await response.json();
        ownerSignIn.reset();
        resetSignInCode(ownerSignIn);
        await refreshTeamNavigation(true);
        if (member.role === "owner" || member.role === "admin") {
            managerSession = true;
            await loadMembers();
            return;
        }
        return `Signed in as ${member.name} (${roleLabels[member.role]}). Team member management requires Owner or Administrator access.`;
    });
};
access.onsubmit = event => {
    event.preventDefault();
    void task(async () => {
        await loadMembers();
        sessionStorage.setItem("cueporchOperator", credential.value);
        void refreshTeamNavigation(true).catch(() => { });
    });
};
credential.value = sessionStorage.getItem("cueporchOperator") || "";
if (authorization()) {
    void task(async () => {
        try {
            await loadMembers();
        }
        catch (error) {
            signInGate.hidden = false;
            throw error;
        }
    });
}
setupVimeoRoster(call, authorization, loadMembers);
