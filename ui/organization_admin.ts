import {checked, sessionMarker, teamRequest} from "./team_api.js";

interface RosterMember {
  id: string;
  name: string;
  login: string;
  role: string;
  state: string;
  joined: number | null;
  invite_expires: number | null;
  sign_in_ready: boolean;
  reset_pending: boolean;
}

interface Snapshot {
  workspace: {id: string | null; name: string; enrolled: boolean};
  can_create: boolean;
  organization: {id: string; name: string; revision: string; created: number} | null;
  members: RosterMember[];
  workspace_accounts?: WorkspaceAccount[];
  mismatch?: boolean;
}

interface WorkspaceAccount {
  member: string;
  member_name: string;
  workspace: string;
  workspace_name: string;
  account: string;
  account_name: string;
  account_email: string;
  role: string | null;
  suspended: boolean;
  available: boolean;
  state: string;
}

interface PropagationResult {
  workspace: string;
  workspace_name: string;
  account: string;
  status: string;
  reason: string;
}

const workspaceRoleLabels: Record<string, string> = {
  admin: "Administrator",
  contributor_plus: "Contributor Plus",
  contributor: "Contributor",
  viewer: "Viewer",
};

const status = document.querySelector<HTMLParagraphElement>("#organizationAdminStatus")!;
const create = document.querySelector<HTMLElement>("#organizationCreate")!;
const createForm = document.querySelector<HTMLFormElement>("#organizationCreateForm")!;
const createMissing = document.querySelector<HTMLElement>("#organizationCreateMissing")!;
const admin = document.querySelector<HTMLElement>("#organizationAdmin")!;
const adminName = document.querySelector<HTMLElement>("#organizationAdminName")!;
const adminWorkspace = document.querySelector<HTMLElement>("#organizationAdminWorkspace")!;
const inviteForm = document.querySelector<HTMLFormElement>("#organizationInviteForm")!;
const invitation = document.querySelector<HTMLElement>("#organizationInvitation")!;
const invitationLink = invitation.querySelector<HTMLInputElement>("input")!;
const invitationLabel = document.querySelector<HTMLElement>("#organizationInvitationLabel")!;
const invitationHelp = document.querySelector<HTMLParagraphElement>("#organizationInvitationHelp")!;
const copyLink = document.querySelector<HTMLButtonElement>("#organizationCopyLink")!;
const message = document.querySelector<HTMLParagraphElement>("#organizationAdminMessage")!;
const roster = document.querySelector<HTMLUListElement>("#organizationRoster")!;
const propagateWorkspace = document.querySelector<HTMLInputElement>("#organizationPropagateWorkspace")!;
const workspaceAccounts = document.querySelector<HTMLUListElement>("#organizationWorkspaceAccounts")!;

function call(path = "", method = "GET", body: object = {}) {
  const address = path ? "organization/" + path : "organization";
  return teamRequest(address, method, body, sessionMarker);
}

function label(value: string) {
  return value.replaceAll("_", " ");
}

function propagationNote(results?: PropagationResult[]) {
  if (!results) return "";
  const updated = results.filter(item => item.status === "updated").length;
  const skipped = results.length - updated;
  return ` Linked workspace accounts updated: ${updated}${skipped ? `; skipped: ${skipped}` : ""}.`;
}

function failure(text: string) {
  message.textContent = "";
  status.textContent = text;
}

function signedOut(response: Response) {
  if (response.status === 401) {
    failure("Sign in to your workspace account as the Owner, then reload this page.");
    return true;
  }
  if (response.status === 403) {
    failure("Only this workspace Owner can manage organization members.");
    return true;
  }
  return false;
}

function showInvitation(
  data: {member: {name: string}; url: string},
  purpose: "claim" | "reset" = "claim",
) {
  invitationLink.value = data.url;
  invitation.hidden = false;
  if (purpose === "reset") {
    invitationLabel.textContent = "Organization sign-in reset link";
    invitationHelp.textContent = "Copy this single-use reset link. It expires in seven days and stops working when it is used, replaced or canceled. It opens on this server. Current organization sessions stay signed in until the member redeems it; redeeming it ends all of that member's organization sessions. It does not change a workspace account, role, session, file or access.";
    message.textContent = `Created a single-use organization sign-in reset link for ${data.member.name}.`;
    return;
  }
  invitationLabel.textContent = "Single-use invitation link";
  invitationHelp.textContent = "Send this link privately. The member opens it in a browser on another device within seven days to claim the invitation and set an organization sign-in. Only the claim is remote; workspace access still needs that workspace's own invitation.";
  message.textContent = `Created a single-use invitation for ${data.member.name}.`;
}

function draw(snapshot: Snapshot) {
  status.textContent = "";
  message.textContent = "";
  if (snapshot.mismatch) {
    create.hidden = true;
    admin.hidden = true;
    failure("This workspace's stable identity does not match the organization anchor. Restore workspace.json or contact the operator.");
    return;
  }
  if (snapshot.organization === null) {
    admin.hidden = true;
    create.hidden = false;
    createMissing.hidden = snapshot.can_create;
    createForm.hidden = !snapshot.can_create;
    return;
  }
  create.hidden = true;
  admin.hidden = false;
  adminName.textContent = snapshot.organization.name;
  adminWorkspace.textContent = snapshot.workspace.enrolled
    ? `${snapshot.workspace.name} is enrolled in this organization.`
    : `${snapshot.workspace.name} is not enrolled in this organization.`;
  roster.replaceChildren();
  for (const member of snapshot.members) {
    const item = document.createElement("li");
    const title = document.createElement("strong");
    title.textContent = member.name;
    const role = member.role === "owner" ? "Owner" : "Member";
    const state = member.state === "invited"
      ? `invited, link expires ${member.invite_expires ? new Date(member.invite_expires * 1000).toLocaleString() : "unknown"}`
      : member.state;
    item.append(title, ` · ${role} · ${label(state)}`);
    if (member.state === "invited") {
      const resend = document.createElement("button");
      resend.type = "button";
      resend.textContent = "Replace invitation";
      resend.onclick = () => void resendInvitation(member);
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.textContent = "Cancel invitation";
      cancel.onclick = () => void cancelInvitation(member);
      item.append(" ", resend, " ", cancel);
    } else if (member.role !== "owner") {
      if (member.state === "active") {
        if (member.sign_in_ready) {
          const reset = document.createElement("button");
          reset.type = "button";
          reset.textContent = "Reset organization sign-in";
          reset.onclick = () => void resetSignIn(member);
          item.append(" ", reset);
          if (member.reset_pending) {
            const cancelReset = document.createElement("button");
            cancelReset.type = "button";
            cancelReset.textContent = "Cancel reset link";
            cancelReset.onclick = () => void cancelResetLink(member);
            item.append(" ", cancelReset);
          }
        }
        const suspend = document.createElement("button");
        suspend.type = "button";
        suspend.textContent = "Suspend";
        suspend.onclick = () => void setMemberState(member, "suspend");
        item.append(" ", suspend);
      } else if (member.state === "suspended") {
        const reactivate = document.createElement("button");
        reactivate.type = "button";
        reactivate.textContent = "Reactivate";
        reactivate.onclick = () => void setMemberState(member, "reactivate");
        item.append(" ", reactivate);
      }
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "Remove";
      remove.onclick = () => void removeMember(member);
      item.append(" ", remove);
    }
    roster.append(item);
  }
  workspaceAccounts.replaceChildren();
  for (const account of snapshot.workspace_accounts ?? []) {
    const item = document.createElement("li");
    const name = account.account_name || account.account_email || account.account;
    const role = account.role === "owner" ? "Owner" : account.role ? workspaceRoleLabels[account.role] || account.role : label(account.state);
    item.append(`${name} · ${account.member_name} · ${account.workspace_name} · ${role}`);
    if (account.suspended) item.append(" · Suspended");
    if (account.available && account.role && account.role !== "owner") {
      const select = document.createElement("select");
      select.setAttribute("aria-label", `Workspace role for ${name} in ${account.workspace_name}`);
      for (const [value, text] of Object.entries(workspaceRoleLabels)) select.add(new Option(text, value));
      select.value = account.role;
      const save = document.createElement("button");
      save.type = "button";
      save.textContent = "Save workspace role";
      save.onclick = () => void saveWorkspaceRole(account, select.value);
      item.append(" ", select, " ", save);
    }
    workspaceAccounts.append(item);
  }
}

async function saveWorkspaceRole(account: WorkspaceAccount, role: string) {
  message.textContent = "Saving the workspace role…";
  try {
    const response = await call(`members/${account.member}/workspace-role`, "POST", {
      workspace: account.workspace, role,
    });
    if (signedOut(response)) return;
    await checked(response);
    await load();
    message.textContent = "Workspace role saved.";
  } catch (error) {
    message.textContent = error instanceof Error ? error.message : "Could not save this workspace role.";
  }
}

async function load() {
  try {
    const response = await call();
    if (signedOut(response)) return;
    if (!response.ok) {
      failure("Organization members are unavailable right now.");
      return;
    }
    draw(await response.json() as Snapshot);
  } catch {
    failure("Organization members are unavailable right now. Check your connection and try again.");
  }
}

async function resendInvitation(member: RosterMember) {
  message.textContent = "Replacing the invitation…";
  try {
    const created = await call("members/" + member.id + "/invite", "POST", {});
    const response = await checked(created);
    const data = await response.json() as {member: {name: string}; url: string};
    await load();
    showInvitation(data);
  } catch (error) {
    message.textContent = error instanceof Error ? error.message : "Could not replace this invitation.";
  }
}

async function cancelInvitation(member: RosterMember) {
  if (!confirm(`Cancel the pending invitation for ${member.name}?`)) return;
  message.textContent = "Canceling the invitation…";
  try {
    await checked(await call("members/" + member.id, "DELETE", {}));
    invitation.hidden = true;
    await load();
  } catch (error) {
    message.textContent = error instanceof Error ? error.message : "Could not cancel this invitation.";
  }
}

async function setMemberState(member: RosterMember, action: "suspend" | "reactivate") {
  const verb = action === "suspend" ? "Suspend" : "Reactivate";
  const propagate = propagateWorkspace.checked;
  const detail = action === "suspend"
    ? propagate
      ? "Their organization sessions, pending invitations and reset links, access requests and account links will end. Their linked workspace accounts will also be suspended."
      : "Their organization sessions, pending invitations and reset links, access requests and account links will end. Their workspace account and work stay unchanged."
    : propagate
      ? "They can sign in to the organization again, and their linked workspace suspensions will be lifted."
      : "They can sign in to the organization again with their existing organization credential.";
  if (!confirm(`${verb} ${member.name}? ${detail}`)) return;
  message.textContent = action === "suspend" ? "Suspending the member…" : "Reactivating the member…";
  try {
    const response = await call("members/" + member.id + "/" + action, "POST", propagate ? {propagate: true} : {});
    if (signedOut(response)) return;
    const payload = await (await checked(response)).json() as Snapshot & {propagation?: PropagationResult[]};
    await load();
    const base = action === "suspend" ? "Member suspended." : "Member reactivated.";
    message.textContent = base + propagationNote(payload.propagation);
  } catch (error) {
    message.textContent = error instanceof Error
      ? error.message
      : action === "suspend" ? "Could not suspend this member." : "Could not reactivate this member.";
  }
}

async function removeMember(member: RosterMember) {
  const propagate = propagateWorkspace.checked;
  if (!confirm(`Remove ${member.name} from the organization roster? Their organization sessions, invitations, access requests and account links will end. ${propagate
    ? "Their linked workspace accounts will also be removed."
    : "Their workspace account, role, sessions, files and access stay unchanged."}`)) return;
  message.textContent = "Removing the member…";
  try {
    const response = await call("members/" + member.id + "/remove", "POST", propagate ? {propagate: true} : {});
    if (signedOut(response)) return;
    const payload = await (await checked(response)).json() as Snapshot & {propagation?: PropagationResult[]};
    invitation.hidden = true;
    await load();
    message.textContent = payload.propagation
      ? `Member removed from the roster.${propagationNote(payload.propagation)}`
      : "Member removed from the roster. Their workspace accounts and work are unchanged.";
  } catch (error) {
    message.textContent = error instanceof Error ? error.message : "Could not remove this member.";
  }
}

async function resetSignIn(member: RosterMember) {
  if (!confirm(`Create a single-use organization sign-in reset link for ${member.name}? Current organization sessions stay signed in until the member redeems it. Redeeming it ends every organization session for that member.`)) return;
  message.textContent = "Creating the reset link…";
  try {
    const created = await call("members/" + member.id + "/sign-in/reset", "POST", {});
    const response = await checked(created);
    const data = await response.json() as {member: {name: string}; url: string};
    await load();
    showInvitation(data, "reset");
  } catch (error) {
    message.textContent = error instanceof Error ? error.message : "Could not create this organization sign-in reset link.";
  }
}

async function cancelResetLink(member: RosterMember) {
  if (!confirm(`Cancel the pending organization sign-in reset link for ${member.name}? The link will stop working.`)) return;
  message.textContent = "Canceling the reset link…";
  try {
    await checked(await call("members/" + member.id + "/sign-in/reset", "DELETE", {}));
    invitation.hidden = true;
    await load();
    message.textContent = "Reset link canceled. The older link no longer works.";
  } catch (error) {
    message.textContent = error instanceof Error ? error.message : "Could not cancel this reset link.";
  }
}

createForm.onsubmit = async event => {
  event.preventDefault();
  const input = createForm.querySelector<HTMLInputElement>("[name=name]")!;
  const name = input.value.trim();
  if (!name) {
    status.textContent = "Enter an organization name.";
    return;
  }
  const button = createForm.querySelector("button")!;
  button.disabled = true;
  status.textContent = "Creating the organization…";
  try {
    const created = await call("", "POST", {name});
    if (signedOut(created)) return;
    await checked(created);
    await load();
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : "Could not create the organization.";
  } finally {
    button.disabled = false;
  }
};

inviteForm.onsubmit = async event => {
  event.preventDefault();
  const input = inviteForm.querySelector<HTMLInputElement>("[name=name]")!;
  const name = input.value.trim();
  if (!name) {
    message.textContent = "Enter the member's name.";
    return;
  }
  const button = inviteForm.querySelector("button")!;
  button.disabled = true;
  message.textContent = "Creating the invitation…";
  try {
    const created = await call("members", "POST", {name, role: "member"});
    if (signedOut(created)) return;
    if (!created.ok) {
      await checked(created);
      return;
    }
    input.value = "";
    await load();
    showInvitation(await created.json() as {member: {name: string}; url: string});
  } catch (error) {
    message.textContent = error instanceof Error ? error.message : "Could not create the invitation.";
  } finally {
    button.disabled = false;
  }
};

copyLink.onclick = async () => {
  try {
    await navigator.clipboard.writeText(invitationLink.value);
    message.textContent = "Invitation link copied.";
  } catch {
    invitationLink.select();
    message.textContent = "Select the link and copy it.";
  }
};

void load();
