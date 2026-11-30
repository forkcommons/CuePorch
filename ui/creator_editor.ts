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
const privateModeStatus = document.querySelector<HTMLElement>("#creatorPrivateModeStatus")!;
const privateModePreview = document.querySelector<HTMLButtonElement>("#creatorPrivateModePreview")!;
const privateModeForm = document.querySelector<HTMLFormElement>("#creatorPrivateModeForm")!;
const privateModeImpact = document.querySelector<HTMLElement>("#creatorPrivateModeImpact")!;
const privateModePasswordLabel = document.querySelector<HTMLElement>("#creatorPrivateModePassword")!;
const privateModePassword = privateModeForm.querySelector<HTMLInputElement>("input")!;
const privateModeConfirm = privateModeForm.querySelector<HTMLButtonElement>("button[type=submit]")!;
const privateModeCancel = document.querySelector<HTMLButtonElement>("#creatorPrivateModeCancel")!;
interface PrivateMode {
  enabled: boolean; available: boolean; owned: number; public: number;
  profile_published: boolean; profile_revision: string; revision: string;
  confirmation: "password" | "saml" | null;
}
let mode: PrivateMode;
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

function showPrivateMode(state: PrivateMode) {
  mode = state;
  visible.disabled = state.enabled;
  if (state.enabled) {
    visible.checked = false;
    link.hidden = true;
  }
  privateModePreview.hidden = !state.available;
  privateModeStatus.textContent = state.available
    ? (state.enabled ? "Private Mode is on." : "Private Mode is off.")
    : "Sign in with an eligible team account to change Private Mode.";
}

async function loadPrivateMode() {
  const response = await checked(await teamRequest("profile/private-mode"));
  showPrivateMode(await response.json());
}

privateModePreview.onclick = () => {
  privateModePreview.disabled = true;
  void loadPrivateMode().then(() => {
    if (!mode.available) return;
    privateModeImpact.textContent = mode.enabled
      ? "Your profile and previously public videos stay unpublished. Republish them individually when you’re ready."
      : `Owned videos covered: ${mode.owned}. Set to Public: ${mode.public}. `
        + (mode.profile_published ? "Your published creator profile will be hidden. " : "")
        + "Watch pages will be unavailable while Private Mode is on. Existing embed rules and scoped team and review links still apply.";
    const federated = mode.confirmation === "saml";
    if (federated) privateModeImpact.textContent += " Continue to your organization’s sign-in page to confirm.";
    privateModePasswordLabel.hidden = federated;
    privateModePassword.required = !federated;
    privateModeConfirm.textContent = mode.enabled ? "Disable Private Mode" : "Enable Private Mode";
    privateModeForm.hidden = false;
    (federated ? privateModeConfirm : privateModePassword).focus();
  }).catch(error => { privateModeStatus.textContent = String(error.message || error); })
    .finally(() => { privateModePreview.disabled = false; });
};
privateModeCancel.onclick = () => {
  privateModePassword.value = "";
  privateModeForm.hidden = true;
};
privateModeForm.onsubmit = event => {
  event.preventDefault();
  privateModeConfirm.disabled = privateModePreview.disabled = true;
  const {enabled, revision, profile_revision, confirmation} = mode;
  const target = {enabled: !enabled, revision};
  const federated = confirmation === "saml";
  const body = federated ? target : {...target, password: privateModePassword.value};
  privateModePassword.value = "";
  void teamRequest("profile/private-mode", federated ? "POST" : "PUT", body)
    .then(checked).then(async response => {
      if (federated) {
        const {redirect} = await response.json();
        location.assign(redirect);
        return;
      }
      const updated: PrivateMode = await response.json();
      if (draft.revision === profile_revision) draft.revision = updated.profile_revision;
      showPrivateMode(updated);
      privateModeForm.hidden = true;
    }).catch(error => { privateModeStatus.textContent = String(error.message || error); })
    .finally(() => { privateModeConfirm.disabled = privateModePreview.disabled = false; });
};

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
  await Promise.all([loadBlocks(), loadPrivateMode()]);
  if (notice) status.textContent = notice;
});
