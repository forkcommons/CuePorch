type AccountLink = {
  id: string;
  workspace: {id: string; name: string};
  state: string;
  requested: number;
  expires: number;
  revision: string;
};

type Approval = AccountLink & {
  member: string;
  account: {id: string; name: string; email: string; available: boolean};
};

type Status = {
  workspace: {id: string | null; name: string; revision: string; enrolled: boolean};
  account: {id: string; name: string; email: string};
  organization: {name: string} | null;
  member: {id: string; name: string} | null;
  owner: boolean;
  link: AccountLink | null;
  approvals: Approval[];
};

type LinkedAccount = {
  id: string;
  member: {id: string; name: string};
  account: {id: string; name: string; email: string};
};

type DerivedGrant = {
  id: string;
  work: {id: string; title: string};
  member: {id: string; name: string};
  granted: number;
  revision: string;
  effective: boolean;
  reason: string;
};

type DerivedStatus = {
  available: boolean;
  owner: boolean;
  links: LinkedAccount[];
  works: {id: string; title: string}[];
  grants: DerivedGrant[];
};

const root = document.querySelector<HTMLElement>("#organizationLink")!;
const linkApi = root.dataset.linkApi || "/api/team/organization-link";
const linkBase = root.dataset.linkBase || "/api/team/organization-links/";
const grantApi = root.dataset.grantApi === undefined
  ? "/api/team/organization-grants" : root.dataset.grantApi;
const message = document.querySelector<HTMLParagraphElement>("#organizationLinkMessage")!;
const signIn = document.querySelector<HTMLElement>("#organizationLinkSignIn")!;
const ready = document.querySelector<HTMLElement>("#organizationLinkReady")!;
const workspace = document.querySelector<HTMLElement>("#organizationLinkWorkspace")!;
const account = document.querySelector<HTMLElement>("#organizationLinkAccount")!;
const organization = document.querySelector<HTMLElement>("#organizationLinkOrganization")!;
const member = document.querySelector<HTMLElement>("#organizationLinkMember")!;
const own = document.querySelector<HTMLElement>("#organizationLinkOwn")!;
const noOrganization = document.querySelector<HTMLElement>("#organizationLinkNoOrganization")!;
const state = document.querySelector<HTMLElement>("#organizationLinkState")!;
const propose = document.querySelector<HTMLButtonElement>("#organizationLinkPropose")!;
const cancel = document.querySelector<HTMLButtonElement>("#organizationLinkCancel")!;
const unlink = document.querySelector<HTMLButtonElement>("#organizationLinkUnlink")!;
const owner = document.querySelector<HTMLElement>("#organizationLinkOwner")!;
const approvals = document.querySelector<HTMLElement>("#organizationLinkApprovals")!;
const grantSection = document.querySelector<HTMLElement>("#organizationGrant")!;
const grantEmpty = document.querySelector<HTMLElement>("#organizationGrantEmpty")!;
const grantLink = document.querySelector<HTMLSelectElement>("#organizationGrantLink")!;
const grantWork = document.querySelector<HTMLSelectElement>("#organizationGrantWork")!;
const grantCreate = document.querySelector<HTMLButtonElement>("#organizationGrantCreate")!;
const grantList = document.querySelector<HTMLElement>("#organizationGrantList")!;

const headers = {"Content-Type": "application/json", "X-CuePorch-Team": "1"};

function label(value: string) {
  return value.replaceAll("_", " ");
}

const grantReasons: Record<string, string> = {
  member_inactive: "the organization member is no longer active",
  workspace_inactive: "this workspace is no longer enrolled in the organization",
  link_inactive: "the organization link is no longer active",
  link_changed: "the link no longer matches this grant",
};

function grantReason(value: string) {
  return grantReasons[value] || "this grant is not effective";
}

function date(value: number) {
  return new Date(value * 1000).toLocaleString();
}

function setMessage(value: string) {
  message.textContent = value;
}

async function request(path: string, body?: Record<string, unknown>,
                       fallback = "The account link could not be updated.") {
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: body ? headers : undefined,
    body: body ? JSON.stringify(body) : undefined,
    cache: "no-store",
  });
  if (response.status === 401) {
    showSignIn();
    setMessage("Sign in to your workspace account first.");
    return null;
  }
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    setMessage(typeof data.error === "string" ? data.error : fallback);
    return null;
  }
  return response;
}

function showSignIn() {
  signIn.hidden = false;
  ready.hidden = true;
}

function render(data: Status) {
  signIn.hidden = true;
  ready.hidden = false;
  workspace.textContent = data.workspace.name || "This workspace";
  account.textContent = data.account.name + " (" + data.account.email + ")";
  organization.textContent = data.organization?.name || "Not signed in";
  member.textContent = data.member?.name || "Not signed in";
  noOrganization.hidden = data.member !== null;
  own.hidden = data.member === null;
  owner.hidden = !data.owner;
  grantSection.hidden = true;
  propose.hidden = true;
  cancel.hidden = true;
  unlink.hidden = true;
  state.textContent = "";
  if (data.member && !data.workspace.enrolled) {
    state.textContent = "This workspace is not enrolled in the organization. Its owner must add it to the directory first.";
    return;
  }
  if (data.link) {
    state.textContent = "Link status: " + label(data.link.state) + ".";
    if (data.link.state === "proposed") {
      state.textContent += " Waiting for the workspace Owner to approve it.";
      cancel.hidden = false;
    } else if (data.link.state === "active") {
      state.textContent += " No workspace access was granted or changed.";
      unlink.hidden = false;
    } else {
      propose.hidden = false;
    }
  } else {
    state.textContent = "No link exists between this workspace account and your organization membership.";
    propose.hidden = false;
  }
  propose.onclick = () => {
    if (data.workspace.revision) {
      void act(linkApi, {
        revision: data.workspace.revision,
        confirm: true,
      });
    }
  };
  cancel.onclick = () => {
    if (data.link) {
      void act(linkBase + data.link.id + "/cancel", {
        revision: data.link.revision,
        confirm: true,
      });
    }
  };
  unlink.onclick = () => {
    if (data.link) {
      void act(linkBase + data.link.id + "/unlink", {
        revision: data.link.revision,
        confirm: true,
      });
    }
  };
  renderApprovals(data);
}

function renderApprovals(data: Status) {
  approvals.replaceChildren();
  const open = data.approvals.filter(link => link.state === "proposed");
  const active = data.approvals.filter(link => link.state === "active");
  if (open.length === 0 && active.length === 0) {
    const empty = document.createElement("p");
    empty.textContent = "No pending or active links for this workspace.";
    approvals.append(empty);
    return;
  }
  for (const link of open) {
    const item = document.createElement("article");
    const title = document.createElement("h3");
    title.textContent = link.member + " → " + (link.account.name || link.account.email || "workspace account");
    const detail = document.createElement("p");
    detail.textContent = "Requested " + date(link.requested) + ". Expires " + date(link.expires) + ".";
    if (!link.account.available) {
      detail.textContent += " The workspace account is no longer available.";
    }
    const approve = document.createElement("button");
    approve.type = "button";
    approve.textContent = "Approve";
    approve.disabled = !link.account.available;
    approve.onclick = () => void act(linkBase + link.id + "/approve", {
      revision: link.revision,
      confirm: true,
    });
    const decline = document.createElement("button");
    decline.type = "button";
    decline.textContent = "Decline";
    decline.onclick = () => void act(linkBase + link.id + "/decline", {
      revision: link.revision,
      confirm: true,
    });
    item.append(title, detail, approve, decline);
    approvals.append(item);
  }
  for (const link of active) {
    const item = document.createElement("article");
    const title = document.createElement("h3");
    title.textContent = link.member + " → " + (link.account.name || link.account.email || "workspace account");
    const detail = document.createElement("p");
    detail.textContent = "Active since " + date(link.requested) + ".";
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "Unlink";
    remove.onclick = () => void act(linkBase + link.id + "/unlink", {
      revision: link.revision,
      confirm: true,
    });
    item.append(title, detail, remove);
    approvals.append(item);
  }
}

function renderGrants(data: DerivedStatus) {
  grantSection.hidden = !data.owner || (!data.available && data.grants.length === 0);
  grantList.replaceChildren();
  if (!data.owner) return;
  grantLink.replaceChildren();
  for (const link of data.links) {
    const option = document.createElement("option");
    option.value = link.id;
    option.textContent = link.member.name + " → " + (link.account.name || link.account.email);
    grantLink.append(option);
  }
  grantWork.replaceChildren();
  for (const work of data.works) {
    const option = document.createElement("option");
    option.value = work.id;
    option.textContent = work.title;
    grantWork.append(option);
  }
  grantEmpty.hidden = data.links.length > 0 && data.works.length > 0;
  grantEmpty.textContent = data.links.length === 0
    ? "No active linked account is available for a new grant."
    : "No private video is available for a new grant. Withdraw an existing grant below to free its video.";
  grantCreate.disabled = data.links.length === 0 || data.works.length === 0;
  grantCreate.onclick = () => {
    if (!grantLink.value || !grantWork.value) return;
    void act(grantApi, {
      link: grantLink.value,
      work: grantWork.value,
      confirm: true,
    }, "The organization-derived grant was created.",
       "Could not create the organization-derived grant.");
  };
  for (const grant of data.grants) {
    const item = document.createElement("article");
    const title = document.createElement("h3");
    title.textContent = grant.work.title;
    const detail = document.createElement("p");
    detail.textContent = grant.effective
      ? "View-only for " + grant.member.name + ". Granted " + date(grant.granted) + "."
      : "No access for " + grant.member.name + ": " + grantReason(grant.reason)
        + ". Withdraw this grant to free the video for a new link. Granted "
        + date(grant.granted) + ".";
    const withdraw = document.createElement("button");
    withdraw.type = "button";
    withdraw.textContent = "Withdraw";
    withdraw.onclick = () => void act(
      grantApi + "/" + grant.id + "/withdraw",
      {revision: grant.revision, confirm: true},
      "The organization-derived grant was withdrawn.",
      "Could not withdraw the organization-derived grant.",
    );
    item.append(title, detail, withdraw);
    grantList.append(item);
  }
}

async function act(path: string, body: Record<string, unknown>,
                   success = "The account link was updated.",
                   failure = "Could not update the account link. Check your connection and try again.") {
  setMessage("Saving...");
  try {
    const response = await request(path, body, failure);
    if (!response) return;
    setMessage(path.endsWith("/decline") ? "The account link was declined." : success);
    await load();
  } catch {
    setMessage(failure);
  }
}

async function load() {
  try {
    const [response, grantsResponse] = await Promise.all([
      fetch(linkApi, {cache: "no-store"}),
      grantApi ? fetch(grantApi, {cache: "no-store"}) : Promise.resolve(null),
    ]);
    if (response.status === 401 || grantsResponse?.status === 401) {
      showSignIn();
      return;
    }
    if (!response.ok) {
      setMessage("Organization identity is unavailable right now.");
      return;
    }
    render(await response.json() as Status);
    if (grantsResponse?.ok) {
      renderGrants(await grantsResponse.json() as DerivedStatus);
    }
  } catch {
    setMessage("Organization identity is unavailable right now.");
  }
}

void load();
