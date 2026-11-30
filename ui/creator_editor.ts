import {checked, sessionMarker, teamRequest} from "./team_api.js";

interface Video {id: string; title: string}
const metadataFields = ["role", "project_type", "intended_use"] as const;
type WorkMetadata = Partial<Record<typeof metadataFields[number], string>>;
interface Draft {
  handle: string; name: string; bio: string; links: string[]; visible: boolean; cover: string | null;
  featured: string[]; revision: string; url: string | null; videos: Video[];
  avatar: string | null; location: string; show_upload_dates: boolean; work_metadata: Record<string, WorkMetadata>;
}

const editor = document.querySelector<HTMLElement>("#creatorEditor")!;
const form = document.querySelector<HTMLFormElement>("#creatorForm")!;
const status = document.querySelector<HTMLElement>("#creatorStatus")!;
const available = document.querySelector<HTMLSelectElement>("#creatorVideo")!;
const add = document.querySelector<HTMLButtonElement>("#creatorAdd")!;
const list = document.querySelector<HTMLOListElement>("#creatorFeatured")!;
const link = document.querySelector<HTMLAnchorElement>("#publicCreatorLink")!;
const name = form.elements.namedItem("name") as HTMLInputElement;
const handle = form.elements.namedItem("handle") as HTMLInputElement;
const bio = form.elements.namedItem("bio") as HTMLTextAreaElement;
const links = form.elements.namedItem("links") as HTMLTextAreaElement;
const visible = form.elements.namedItem("visible") as HTMLInputElement;
const locationField = form.elements.namedItem("location") as HTMLInputElement;
const showDates = form.elements.namedItem("show_upload_dates") as HTMLInputElement;
const avatar = form.elements.namedItem("avatar") as HTMLInputElement;
const removeAvatar = form.elements.namedItem("remove_avatar") as HTMLInputElement;
const avatarPreview = document.querySelector<HTMLImageElement>("#creatorAvatarPreview")!;
const avatarRemoval = document.querySelector<HTMLElement>("#creatorAvatarRemoval")!;
const workChoice = document.querySelector<HTMLSelectElement>("#creatorWork")!;
const workFields = document.querySelector<HTMLElement>("#creatorWorkFields")!;
const cover = form.elements.namedItem("cover") as HTMLSelectElement;
const save = form.querySelector<HTMLButtonElement>("button[type=submit]")!;
interface BlockItem {id: string; name: string; blocked: boolean}
interface BlockPage {items: BlockItem[]; more: boolean}

const blockList = document.querySelector<HTMLUListElement>("#creatorBlockList")!;
const previousBlocks = document.querySelector<HTMLButtonElement>("#creatorBlocksPrevious")!;
const nextBlocks = document.querySelector<HTMLButtonElement>("#creatorBlocksNext")!;
let draft: Draft;

function control(label: string, title: string, disabled: boolean, action: () => void) {
  const button = document.createElement("button");
  button.type = "button";
  button.textContent = label;
  button.setAttribute("aria-label", `${label} ${title}`);
  button.disabled = disabled;
  button.onclick = () => { action(); showFeatured(); };
  return button;
}

function move(index: number, delta: number) {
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
    item.append(title + " ",
      control("Move up", title, index === 0, () => move(index, -1)),
      control("Move down", title, index === draft.featured.length - 1, () => move(index, 1)),
      control("Remove", title, false, () => { draft.featured.splice(index, 1); }));
    return item;
  }));
}

function show(settings: Draft) {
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
  if (draft.avatar) avatarPreview.src = draft.avatar;
  else avatarPreview.removeAttribute("src");
  const priorWork = workChoice.value;
  workChoice.replaceChildren(new Option("Choose a video", ""),
    ...draft.videos.map(video => new Option(video.title, video.id)));
  workChoice.value = draft.videos.some(video => video.id === priorWork) ? priorWork : "";
  workChoice.disabled = !draft.videos.length;
  showWork();
  cover.replaceChildren(new Option("No cover", ""),
    ...draft.videos.map(video => new Option(video.title, video.id)));
  cover.value = draft.cover || "";
  link.hidden = !draft.visible || !draft.url;
  if (draft.url) link.href = draft.url;
  showFeatured();
  editor.hidden = false;
}

function showWork() {
  workFields.hidden = !workChoice.value;
  const values = draft.work_metadata[workChoice.value];
  for (const key of metadataFields) {
    const field = form.elements.namedItem(key) as HTMLInputElement;
    field.value = values?.[key] || "";
    field.oninput = () => {
      const metadata = draft.work_metadata[workChoice.value] ??= {};
      metadata[key] = field.value;
    };
  }
}

async function task(run: () => Promise<void>) {
  status.textContent = "";
  try {
    await run();
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : String(error);
  }
}

async function loadBlocks(page = 1): Promise<void> {
  const response = await checked(await teamRequest(`profile/blocks?page=${page}`));
  const {items, more}: BlockPage = await response.json();
  if (!items.length && page > 1) return loadBlocks(page - 1);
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
  if (!available.value) return;
  draft.featured.push(available.value);
  showFeatured();
};
workChoice.onchange = showWork;
avatar.onchange = () => { if (avatar.files?.length) removeAvatar.checked = false; };
removeAvatar.onchange = () => { if (removeAvatar.checked) avatar.value = ""; };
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
    let result: Response;
    const image = avatar.files?.[0];
    if (image) {
      const body = new FormData();
      body.set("settings", JSON.stringify(settings));
      body.set("avatar", image);
      result = await fetch("/api/team/profile", {method: "PUT", headers: {"X-CuePorch-Team": "1"}, body});
    } else {
      result = await teamRequest("profile", "PUT", settings);
    }
    const response = await checked(result);
    show(await response.json());
    status.textContent = "Creator profile saved.";
  }).finally(() => { save.disabled = false; });
};
void task(async () => {
  let settings: Draft = await (await checked(await teamRequest("profile"))).json();
  let notice = "";
  if (new URLSearchParams(location.search).get("fromVimeo") === "1") {
    if (settings.revision) {
      notice = "Your existing creator profile was left as saved.";
    } else {
      try {
        const response = await checked(await fetch("/api/migration/profile", {
          headers: {Authorization: "Bearer " + sessionMarker},
        }));
        const source: Pick<Draft, "name" | "bio" | "links"> = await response.json();
        settings = {...settings, name: source.name, bio: source.bio, links: source.links};
        notice = "Vimeo profile loaded. Choose a handle and save when ready.";
      } catch {
        notice = "To load a Vimeo draft, preview the transfer and sign in as a workspace Owner or Administrator.";
      }
    }
  }
  show(settings);
  await loadBlocks();
  if (notice) status.textContent = notice;
});
