const root = document.querySelector("#organizationLink");
const linkApi = root.dataset.linkApi || "/api/team/organization-link";
const linkBase = root.dataset.linkBase || "/api/team/organization-links/";
const grantApi = root.dataset.grantApi === undefined
    ? "/api/team/organization-grants" : root.dataset.grantApi;
const message = document.querySelector("#organizationLinkMessage");
const signIn = document.querySelector("#organizationLinkSignIn");
const ready = document.querySelector("#organizationLinkReady");
const workspace = document.querySelector("#organizationLinkWorkspace");
const account = document.querySelector("#organizationLinkAccount");
const organization = document.querySelector("#organizationLinkOrganization");
const member = document.querySelector("#organizationLinkMember");
const own = document.querySelector("#organizationLinkOwn");
const noOrganization = document.querySelector("#organizationLinkNoOrganization");
const state = document.querySelector("#organizationLinkState");
const propose = document.querySelector("#organizationLinkPropose");
const cancel = document.querySelector("#organizationLinkCancel");
const unlink = document.querySelector("#organizationLinkUnlink");
const owner = document.querySelector("#organizationLinkOwner");
const approvals = document.querySelector("#organizationLinkApprovals");
const grantSection = document.querySelector("#organizationGrant");
const grantEmpty = document.querySelector("#organizationGrantEmpty");
const grantLink = document.querySelector("#organizationGrantLink");
const grantWork = document.querySelector("#organizationGrantWork");
const grantCreate = document.querySelector("#organizationGrantCreate");
const grantList = document.querySelector("#organizationGrantList");
const headers = { "Content-Type": "application/json", "X-CuePorch-Team": "1" };
function label(value) {
    return value.replaceAll("_", " ");
}
const grantReasons = {
    member_inactive: "the organization member is no longer active",
    workspace_inactive: "this workspace is no longer enrolled in the organization",
    link_inactive: "the organization link is no longer active",
    link_changed: "the link no longer matches this grant",
};
function grantReason(value) {
    return grantReasons[value] || "this grant is not effective";
}
function date(value) {
    return new Date(value * 1000).toLocaleString();
}
function setMessage(value) {
    message.textContent = value;
}
async function request(path, body, fallback = "The account link could not be updated.") {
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
function render(data) {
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
        }
        else if (data.link.state === "active") {
            state.textContent += " No workspace access was granted or changed.";
            unlink.hidden = false;
        }
        else {
            propose.hidden = false;
        }
    }
    else {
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
function renderApprovals(data) {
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
function renderGrants(data) {
    grantSection.hidden = !data.owner || (!data.available && data.grants.length === 0);
    grantList.replaceChildren();
    if (!data.owner)
        return;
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
        if (!grantLink.value || !grantWork.value)
            return;
        void act(grantApi, {
            link: grantLink.value,
            work: grantWork.value,
            confirm: true,
        }, "The organization-derived grant was created.", "Could not create the organization-derived grant.");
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
        withdraw.onclick = () => void act(grantApi + "/" + grant.id + "/withdraw", { revision: grant.revision, confirm: true }, "The organization-derived grant was withdrawn.", "Could not withdraw the organization-derived grant.");
        item.append(title, detail, withdraw);
        grantList.append(item);
    }
}
async function act(path, body, success = "The account link was updated.", failure = "Could not update the account link. Check your connection and try again.") {
    setMessage("Saving...");
    try {
        const response = await request(path, body, failure);
        if (!response)
            return;
        setMessage(path.endsWith("/decline") ? "The account link was declined." : success);
        await load();
    }
    catch {
        setMessage(failure);
    }
}
async function load() {
    try {
        const [response, grantsResponse] = await Promise.all([
            fetch(linkApi, { cache: "no-store" }),
            grantApi ? fetch(grantApi, { cache: "no-store" }) : Promise.resolve(null),
        ]);
        if (response.status === 401 || grantsResponse?.status === 401) {
            showSignIn();
            return;
        }
        if (!response.ok) {
            setMessage("Organization identity is unavailable right now.");
            return;
        }
        render(await response.json());
        if (grantsResponse?.ok) {
            renderGrants(await grantsResponse.json());
        }
    }
    catch {
        setMessage("Organization identity is unavailable right now.");
    }
}
void load();
export {};
