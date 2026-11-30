import { checked, sessionMarker, teamRequest } from "./team_api.js";
const metadataFields = ["role", "project_type", "intended_use"];
const editor = document.querySelector("#creatorEditor");
const form = document.querySelector("#creatorForm");
const status = document.querySelector("#creatorStatus");
const available = document.querySelector("#creatorVideo");
const add = document.querySelector("#creatorAdd");
const list = document.querySelector("#creatorFeatured");
const link = document.querySelector("#publicCreatorLink");
const name = form.elements.namedItem("name");
const handle = form.elements.namedItem("handle");
const bio = form.elements.namedItem("bio");
const links = form.elements.namedItem("links");
const visible = form.elements.namedItem("visible");
const locationField = form.elements.namedItem("location");
const showDates = form.elements.namedItem("show_upload_dates");
const avatar = form.elements.namedItem("avatar");
const removeAvatar = form.elements.namedItem("remove_avatar");
const avatarPreview = document.querySelector("#creatorAvatarPreview");
const avatarRemoval = document.querySelector("#creatorAvatarRemoval");
const workChoice = document.querySelector("#creatorWork");
const workFields = document.querySelector("#creatorWorkFields");
const cover = form.elements.namedItem("cover");
const save = form.querySelector("button[type=submit]");
const blockList = document.querySelector("#creatorBlockList");
const previousBlocks = document.querySelector("#creatorBlocksPrevious");
const nextBlocks = document.querySelector("#creatorBlocksNext");
let draft;
function control(label, title, disabled, action) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.setAttribute("aria-label", `${label} ${title}`);
    button.disabled = disabled;
    button.onclick = () => { action(); showFeatured(); };
    return button;
}
function move(index, delta) {
    const [video] = draft.featured.splice(index, 1);
    draft.featured.splice(index + delta, 0, video);
}
function showFeatured() {
    const videos = new Map(draft.videos.map(video => [video.id, video.title]));
    const options = draft.videos.filter(video => !draft.featured.includes(video.id));
    available.replaceChildren(...options.map(video => new Option(video.title, video.id)));
    add.disabled = options.length === 0 || draft.featured.length >= 24;
    list.replaceChildren(...draft.featured.map((uid, index) => {
        const item = document.createElement("li");
        const title = videos.get(uid) || uid;
        item.append(title + " ", control("Move up", title, index === 0, () => move(index, -1)), control("Move down", title, index === draft.featured.length - 1, () => move(index, 1)), control("Remove", title, false, () => { draft.featured.splice(index, 1); }));
        return item;
    }));
}
function show(settings) {
    draft = settings;
    draft.work_metadata = Object.assign(Object.create(null), settings.work_metadata);
    name.value = draft.name;
    handle.value = draft.handle;
    bio.value = draft.bio;
    links.value = draft.links.join("\n");
    visible.checked = draft.visible;
    locationField.value = draft.location;
    showDates.checked = draft.show_upload_dates;
    avatar.value = "";
    removeAvatar.checked = false;
    avatarPreview.hidden = avatarRemoval.hidden = !draft.avatar;
    if (draft.avatar)
        avatarPreview.src = draft.avatar;
    else
        avatarPreview.removeAttribute("src");
    const priorWork = workChoice.value;
    workChoice.replaceChildren(new Option("Choose a video", ""), ...draft.videos.map(video => new Option(video.title, video.id)));
    workChoice.value = draft.videos.some(video => video.id === priorWork) ? priorWork : "";
    workChoice.disabled = !draft.videos.length;
    showWork();
    cover.replaceChildren(new Option("No cover", ""), ...draft.videos.map(video => new Option(video.title, video.id)));
    cover.value = draft.cover || "";
    link.hidden = !draft.visible || !draft.url;
    if (draft.url)
        link.href = draft.url;
    showFeatured();
    editor.hidden = false;
}
function showWork() {
    workFields.hidden = !workChoice.value;
    const values = draft.work_metadata[workChoice.value];
    for (const key of metadataFields) {
        const field = form.elements.namedItem(key);
        field.value = values?.[key] || "";
        field.oninput = () => {
            const metadata = draft.work_metadata[workChoice.value] ??= {};
            metadata[key] = field.value;
        };
    }
}
async function task(run) {
    status.textContent = "";
    try {
        await run();
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : String(error);
    }
}
async function loadBlocks(page = 1) {
    const response = await checked(await teamRequest(`profile/blocks?page=${page}`));
    const { items, more } = await response.json();
    if (!items.length && page > 1)
        return loadBlocks(page - 1);
    blockList.replaceChildren();
    if (!items.length) {
        const empty = document.createElement("li");
        empty.textContent = "No viewers to block.";
        blockList.append(empty);
    }
    for (const item of items) {
        const row = document.createElement("li");
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = `${item.blocked ? "Unblock" : "Block"} ${item.name}`;
        button.onclick = () => {
            button.disabled = true;
            void task(async () => {
                const path = `profile/blocks/${encodeURIComponent(item.id)}`;
                await checked(await teamRequest(path, item.blocked ? "DELETE" : "PUT"));
                await loadBlocks(page);
                status.textContent = item.blocked ? "Viewer unblocked." : "Viewer blocked.";
            }).finally(() => { button.disabled = false; });
        };
        row.append(button);
        blockList.append(row);
    }
    previousBlocks.hidden = page <= 1;
    nextBlocks.hidden = !more;
    previousBlocks.onclick = () => void task(() => loadBlocks(page - 1));
    nextBlocks.onclick = () => void task(() => loadBlocks(page + 1));
}
add.onclick = () => {
    if (!available.value)
        return;
    draft.featured.push(available.value);
    showFeatured();
};
workChoice.onchange = showWork;
avatar.onchange = () => { if (avatar.files?.length)
    removeAvatar.checked = false; };
removeAvatar.onchange = () => { if (removeAvatar.checked)
    avatar.value = ""; };
form.onsubmit = event => {
    event.preventDefault();
    save.disabled = true;
    void task(async () => {
        const settings = {
            name: name.value, handle: handle.value, bio: bio.value, visible: visible.checked, cover: cover.value || null,
            links: links.value.split(/\r?\n/).map(value => value.trim()).filter(Boolean),
            revision: draft.revision, featured: draft.featured, location: locationField.value, show_upload_dates: showDates.checked,
            remove_avatar: removeAvatar.checked, work_metadata: draft.work_metadata,
        };
        let result;
        const image = avatar.files?.[0];
        if (image) {
            const body = new FormData();
            body.set("settings", JSON.stringify(settings));
            body.set("avatar", image);
            result = await fetch("/api/team/profile", { method: "PUT", headers: { "X-CuePorch-Team": "1" }, body });
        }
        else {
            result = await teamRequest("profile", "PUT", settings);
        }
        const response = await checked(result);
        show(await response.json());
        status.textContent = "Creator profile saved.";
    }).finally(() => { save.disabled = false; });
};
void task(async () => {
    let settings = await (await checked(await teamRequest("profile"))).json();
    let notice = "";
    if (new URLSearchParams(location.search).get("fromVimeo") === "1") {
        if (settings.revision) {
            notice = "Your existing creator profile was left as saved.";
        }
        else {
            try {
                const response = await checked(await fetch("/api/migration/profile", {
                    headers: { Authorization: "Bearer " + sessionMarker },
                }));
                const source = await response.json();
                settings = { ...settings, name: source.name, bio: source.bio, links: source.links };
                notice = "Vimeo profile loaded. Choose a handle and save when ready.";
            }
            catch {
                notice = "To load a Vimeo draft, preview the transfer and sign in as a workspace Owner or Administrator.";
            }
        }
    }
    show(settings);
    await loadBlocks();
    if (notice)
        status.textContent = notice;
});
