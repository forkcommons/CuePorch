import { editFolderSlack } from "./folder_slack.js";
import { uploadLibraryFile } from "./library_upload.js";
import { showTeamNavigation } from "./operator_navigation.js";
import { checked, roleLabels, sessionMarker, teamRequest } from "./team_api.js";
import { requestSignInCode, resetSignInCode, signInValues } from "./sign_in_factor.js";
const workspace = document.querySelector("#teamWorkspace");
const status = document.querySelector("#teamStatus");
const join = document.querySelector("#teamJoin");
const signIn = document.querySelector("#teamSignIn");
const library = document.querySelector("#teamLibrary");
const upload = document.querySelector("#teamUpload");
const accountSettings = document.querySelector("#teamAccountSettings");
const accountForms = document.querySelector("#teamAccountForms");
const accountFormTemplate = document.querySelector("#teamAccountFormTemplate");
const accountName = accountFormTemplate?.content.querySelector("#teamAccountName");
const accountEmail = accountFormTemplate?.content.querySelector("#teamAccountEmail");
const accountAddress = document.querySelector("#teamAccountAddress");
const accountCode = accountFormTemplate?.content.querySelector("#teamAccountEmailCode");
const accountStatus = document.querySelector("#teamAccountEditingStatus");
function renderAccountEditing(account) {
    if (!accountName || !accountEmail || !accountAddress || !accountStatus)
        return;
    accountAddress.textContent = account.email;
    accountStatus.textContent = account.reason;
    accountName.hidden = Boolean(account.reason);
    accountEmail.hidden = !account.can_change_email;
    accountName.elements.namedItem("name").value = account.name;
}
if (accountSettings && accountForms && accountName && accountEmail && accountStatus && accountCode) {
    accountSettings.ontoggle = () => {
        if (!accountSettings.open) {
            accountForms.replaceChildren();
            return;
        }
        void task(async () => {
            const account = await (await checked(await teamRequest("account-editing"))).json();
            if (accountSettings.open) {
                renderAccountEditing(account);
                accountForms.replaceChildren(accountName, accountEmail);
            }
        });
    };
    accountName.onsubmit = event => {
        event.preventDefault();
        void task(async () => {
            const saved = await checked(await teamRequest("account-editing", "PUT", Object.fromEntries(new FormData(accountName))));
            renderAccountEditing(await saved.json());
            reveal(await (await checked(await teamRequest("account"))).json());
            accountStatus.textContent = "Team account name saved.";
        }, accountName);
    };
    accountEmail.onsubmit = event => {
        event.preventDefault();
        const confirm = event.submitter?.value === "confirm";
        const body = Object.fromEntries(new FormData(accountEmail));
        void task(async () => {
            const saved = await checked(await teamRequest("account-editing/email", confirm ? "PUT" : "POST", body));
            if (confirm) {
                reveal(await saved.json());
                renderAccountEditing(await (await checked(await teamRequest("account-editing"))).json());
                accountEmail.reset();
                accountCode.hidden = true;
                accountStatus.textContent = "Team email updated.";
            }
            else {
                accountCode.hidden = false;
                accountStatus.textContent = "A verification code was sent to the new email address.";
            }
        }, accountEmail);
    };
}
const search = document.querySelector("#teamSearch");
const clearSearch = document.querySelector("#clearTeamSearch");
const slackForm = document.querySelector("#teamSlackFolder");
const slackFolder = slackForm?.querySelector("select");
const slackDialog = document.querySelector("#teamSlackDialog");
const slackHeading = document.querySelector("#teamSlackHeading");
const slackBody = document.querySelector("#teamSlackBody");
const slackStatus = document.querySelector("#teamSlackDialogStatus");
let managesFolderSlack = false;
const entitlements = {
    owner: "Manage the workspace and its capacity settings.",
    admin: "Manage the workspace Library and team within your assigned permissions.",
    contributor_plus: "Upload to My Library and use advanced tools on videos you can edit.",
    contributor: "Upload to My Library and edit videos you own or have permission to edit.",
    viewer: "View videos shared with your account.",
};
async function openTeamSlack() {
    const option = slackFolder?.selectedOptions[0];
    if (!option?.value || !slackDialog || !slackHeading || !slackBody || !slackStatus)
        return;
    await editFolderSlack({ id: option.value, name: option.text }, {
        request: (path, method = "GET", body, headers) => fetch(path, {
            method, headers: {
                Authorization: `Bearer ${sessionMarker}`,
                ...(body ? { "Content-Type": "application/json" } : {}),
                ...headers,
            },
            body: body ? JSON.stringify(body) : undefined,
        }),
        checked,
        openDialog: title => {
            slackHeading.textContent = title;
            slackStatus.textContent = "";
            slackBody.replaceChildren();
            if (!slackDialog.open)
                slackDialog.showModal();
            return slackBody;
        },
        status: slackStatus,
    });
}
async function showSlackFolders(requestId) {
    if (!managesFolderSlack || !slackForm || !slackFolder)
        return;
    const response = await teamRequest("slack-folders", "GET", {}, sessionMarker);
    if (requestId !== libraryRequest || !managesFolderSlack)
        return;
    if (response.status === 401 || response.status === 403) {
        slackForm.hidden = true;
        slackFolder.replaceChildren();
        slackDialog?.close();
        return;
    }
    const { folders } = await (await checked(response)).json();
    if (requestId !== libraryRequest || !managesFolderSlack)
        return;
    const previous = slackFolder.value;
    slackFolder.replaceChildren(...folders.map(folder => new Option(folder.title, folder.id)));
    if (folders.some(folder => folder.id === previous))
        slackFolder.value = previous;
    slackForm.hidden = folders.length === 0;
    const address = new URL(location.href);
    const result = address.searchParams.get("slack");
    if (result !== "connected" && result !== "cancelled")
        return;
    const folder = address.searchParams.get("folder");
    address.searchParams.delete("slack");
    address.searchParams.delete("folder");
    history.replaceState(null, "", address);
    if (!folders.some(option => option.id === folder))
        return;
    slackFolder.value = folder;
    await openTeamSlack();
    if (slackStatus)
        slackStatus.textContent = result === "connected"
            ? "Slack channel connected." : "Slack channel selection was canceled.";
}
let uploadId = "";
let libraryQuery = "";
let libraryRequest = 0;
async function task(action, form) {
    const submit = form?.querySelector("button");
    if (submit)
        submit.disabled = true;
    status.textContent = "";
    try {
        await action();
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        if (submit)
            submit.disabled = false;
    }
}
function reveal(member) {
    if (!library || !signIn || !upload)
        return;
    if (!member) {
        const activity = library.querySelector(".workspace-activity");
        if (activity)
            activity.open = false;
        if (accountSettings)
            accountSettings.open = false;
        accountForms?.replaceChildren();
        accountName?.reset();
        accountEmail?.reset();
        for (const form of [accountName, accountEmail])
            if (form)
                form.hidden = true;
        accountAddress?.replaceChildren();
        accountStatus?.replaceChildren();
        if (accountCode)
            accountCode.hidden = true;
    }
    signIn.hidden = Boolean(member);
    library.hidden = !member;
    const managesTeam = member?.role === "admin" || member?.role === "owner";
    showTeamNavigation(member);
    library.querySelector("#ownerCapacityLink").hidden = member?.role !== "owner";
    library.querySelector("#teamEntitlement").textContent = member ? entitlements[member.role] : "";
    upload.hidden = !member || member.role === "viewer";
    if (member) {
        if (managesTeam)
            sessionStorage.setItem("cueporchOperator", sessionMarker);
        else
            clearOperatorMarker();
        library.querySelector("#teamIdentity").textContent = `${member.name} · ${roleLabels[member.role]}`;
    }
    else
        clearOperatorMarker();
    managesFolderSlack = member?.role === "contributor" || member?.role === "contributor_plus";
    if (!managesFolderSlack && slackForm) {
        slackForm.hidden = true;
        slackFolder?.replaceChildren();
        slackDialog?.close();
    }
    resetSignInCode(signIn);
}
function clearOperatorMarker() {
    if (sessionStorage.getItem("cueporchOperator") === sessionMarker)
        sessionStorage.removeItem("cueporchOperator");
}
function deleteManagedItem(id, title, kind) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = kind === "work" ? "Delete video" : "Delete subfolder";
    button.setAttribute("aria-label", `${button.textContent} · ${title}`);
    button.onclick = () => {
        const subject = kind === "work" ? "this video" : "this subfolder and its contents";
        if (!window.confirm(`Move ${subject} to Recently Deleted?`))
            return;
        void task(async () => {
            await checked(await teamRequest("folders/recently-deleted", "POST", { kind, items: [id] }, sessionMarker));
            await showVideos();
        });
    };
    return button;
}
function moveManagedVideo(work, destinations) {
    const form = document.createElement("form");
    const move = document.createElement("button");
    move.textContent = "Move video";
    const destination = document.createElement("select");
    destination.setAttribute("aria-label", `Move ${work.title} to folder`);
    destination.append(new Option("Choose a managed folder", ""));
    for (const folder of destinations)
        destination.add(new Option(folder.title, folder.id));
    destination.required = true;
    form.append(destination, move);
    form.onsubmit = event => {
        event.preventDefault();
        void task(async () => {
            await checked(await teamRequest("folders/placement", "PUT", { works: [work.id], folder: destination.value }, sessionMarker));
            await showVideos();
        }, form);
    };
    return form;
}
function folderControls(folder) {
    const item = document.createElement("li");
    const link = document.createElement("a");
    link.href = folder.analytics;
    link.textContent = `${folder.title} analytics`;
    item.append(link);
    for (const [label, creating] of [["Create subfolder", true], ["Edit folder", false]]) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = label;
        button.setAttribute("aria-label", `${label} · ${folder.title}`);
        button.onclick = () => {
            const dialog = document.querySelector("#teamManageFolderDialog");
            const form = dialog.querySelector("form");
            const message = form.querySelector("[role=status]");
            form.querySelector("h3").textContent = `${label} · ${folder.title}`;
            form.querySelector("[name=name]").value = creating ? "" : folder.name;
            form.querySelector("[name=color]").value = folder.color;
            message.textContent = "";
            form.querySelector("#teamCancelManageFolder").onclick = () => dialog.close();
            form.onsubmit = async (event) => {
                event.preventDefault();
                const submit = form.querySelector("button");
                submit.disabled = true;
                try {
                    const path = `folders/${encodeURIComponent(folder.id)}/${creating ? "subfolders" : "details"}`;
                    await checked(await teamRequest(path, creating ? "POST" : "PUT", Object.fromEntries(new FormData(form))));
                    dialog.close();
                    await showVideos();
                }
                catch (error) {
                    if (dialog.open)
                        message.textContent = String(error);
                    else
                        status.textContent = String(error);
                }
                finally {
                    submit.disabled = false;
                }
            };
            dialog.showModal();
        };
        item.append(" ", button);
    }
    if (folder.can_delete)
        item.append(" ", deleteManagedItem(folder.id, folder.title, "folder"));
    return item;
}
async function showVideos() {
    const requestId = ++libraryRequest;
    const query = libraryQuery;
    const response = await teamRequest(query ? "library?" + new URLSearchParams({ q: query }) : "library");
    if (requestId !== libraryRequest)
        return;
    if (response.status === 401) {
        document.querySelector("#teamVideos").replaceChildren();
        reveal();
    }
    const { works, workspaces, folders } = await (await checked(response)).json();
    if (requestId !== libraryRequest)
        return;
    const linked = document.querySelector("#linkedWorkspaces");
    linked.querySelector("ul").replaceChildren(...workspaces.map(workspace => {
        const item = document.createElement("li");
        const link = document.createElement("a");
        link.href = new URL("/team", workspace.origin).href;
        link.rel = "noreferrer";
        link.textContent = workspace.name;
        item.append(link);
        return item;
    }));
    linked.hidden = workspaces.length === 0;
    const managed = document.querySelector("#teamManagedFolders");
    managed.querySelector("ul").replaceChildren(...folders.map(folderControls));
    managed.hidden = folders.length === 0;
    const list = document.querySelector("#teamVideos");
    const empty = document.querySelector("#teamLibraryEmpty");
    list.replaceChildren();
    empty.hidden = works.length > 0;
    empty.textContent = query ? "No videos in your Team Library match your search." : "There are no videos available to you yet.";
    if (clearSearch)
        clearSearch.hidden = !query;
    for (const work of works) {
        const item = document.createElement("li");
        const link = document.createElement("a");
        link.href = work.watch;
        link.textContent = work.title;
        item.append(link);
        if (work.managed_folder) {
            const destinations = folders.filter(folder => folder.id !== work.managed_folder);
            if (destinations.length)
                item.append(moveManagedVideo(work, destinations));
            item.append(" ", deleteManagedItem(work.id, work.title, "work"));
        }
        list.append(item);
    }
    await showSlackFolders(requestId);
}
if (join) {
    const invitation = location.hash.slice(1);
    history.replaceState(null, "", location.pathname);
    if (!/^[A-Za-z0-9_-]{43}$/.test(invitation)) {
        join.hidden = true;
        status.textContent = "Open the complete invitation link to join the team.";
    }
    join.onsubmit = event => {
        event.preventDefault();
        void task(async () => {
            await checked(await teamRequest("join", "POST", { ...Object.fromEntries(new FormData(join)), invitation }));
            join.reset();
            location.assign("/team");
        }, join);
    };
}
else if (signIn && upload && search && clearSearch) {
    if (slackForm)
        slackForm.onsubmit = event => {
            event.preventDefault();
            void task(openTeamSlack, slackForm);
        };
    const searchInput = search.querySelector("[name=q]");
    search.onsubmit = event => {
        event.preventDefault();
        const query = searchInput.value.trim();
        if (new FormData(search).get("scope") === "watch") {
            location.assign("/watch?" + new URLSearchParams({ q: query }));
            return;
        }
        libraryQuery = query;
        void task(showVideos, search);
    };
    clearSearch.onclick = () => {
        searchInput.value = libraryQuery = "";
        searchInput.focus();
        void task(showVideos);
    };
    signIn.querySelector("input[type=email]").oninput = () => resetSignInCode(signIn);
    signIn.onsubmit = event => {
        event.preventDefault();
        void task(async () => {
            const response = await teamRequest("session", "POST", signInValues(signIn, event.submitter));
            if (response.status === 428)
                return requestSignInCode(signIn, status, await response.json());
            await checked(response);
            signIn.reset();
            reveal(await response.json());
            await showVideos();
        }, signIn);
    };
    document.querySelector("#teamSignOut").onclick = () => void task(async () => {
        await checked(await teamRequest("session", "DELETE"));
        libraryRequest += 1;
        libraryQuery = "";
        search.reset();
        clearSearch.hidden = true;
        document.querySelector("#teamVideos").replaceChildren();
        reveal();
    });
    const file = upload.querySelector("input[type=file]");
    const progress = upload.querySelector("progress");
    file.onchange = () => { uploadId = crypto.randomUUID(); };
    upload.onsubmit = event => {
        event.preventDefault();
        const video = file.files?.[0];
        if (!video)
            return;
        const id = uploadId || (uploadId = crypto.randomUUID());
        void task(async () => {
            progress.hidden = false;
            file.disabled = true;
            try {
                await uploadLibraryFile(video, id, "", sessionMarker, null, value => {
                    if (value === null)
                        progress.removeAttribute("value");
                    else
                        progress.value = value;
                }, "/api/team/uploads");
                upload.reset();
                uploadId = "";
                await showVideos();
                status.textContent = "Private video added to My Library.";
            }
            finally {
                progress.hidden = true;
                file.disabled = false;
            }
        }, upload);
    };
    void task(async () => {
        const response = await teamRequest("account");
        if (response.status === 401)
            return reveal();
        reveal(await (await checked(response)).json());
        await showVideos();
    });
}
workspace.hidden = false;
