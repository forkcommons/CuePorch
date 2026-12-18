import { embedBuilder } from "./embed_builder.js";
import {sessionMarker} from "./team_api.js";
import {sharingFields, type Sharing} from "./library_privacy.js";
import {groupPlayback, type State as GroupPlaybackState} from "./group_playback.js";
import {videoAIDrafts} from "./video_ai_drafts.js";

interface VideoDetails {
  title: string;
  folder_path: {id: string; name: string}[];
  description: string;
  embed_pages: string[];
  tags: string[];
  categories: string[];
  credits: {name: string; role: string}[];
  appearances?: string[];
  license: string | null;
  rating: string;
  content: string[];
  realistic_ai: boolean;
  advertisement: boolean;
  allow_viewer_collections?: boolean;
  allow_public_comments: boolean;
  media: {
    bytes: number;
    format: string;
    width?: number;
    height?: number;
    fps?: number;
    audio?: string;
    dynamic_range?: string;
  } | null;
  playback_dynamic_range?: string | null;
  duration_seconds: number | null;
  projection: string | null;
  panorama: string;
  added_at: string | null;
}

interface WorkspaceInfo {
  watch: string | null;
  embed: string | null;
  preview: string | null;
  vimeo_source: boolean;
  editable_privacy: boolean;
}

interface ShareLink {
  watch: string | null;
  embed_url: string | null;
  alias: {slug: string; days: number; expires: number | null; path: string | null} | null;
}

interface EditorialStatus {
  version: string;
  status: string;
}

interface EmailGif {
  id: string;
  start: number;
  end: number;
  path: string;
}

const identify = document.querySelector<HTMLFormElement>("#identify")!;
const key = document.querySelector<HTMLInputElement>("#operatorKey")!;
const status = document.querySelector<HTMLElement>("#detailsStatus")!;
const pane = document.querySelector<HTMLElement>("#videoDetails")!;
const form = document.querySelector<HTMLFormElement>("#videoMeta")!;
const submit = form.querySelector<HTMLButtonElement>("button[type=submit]")!;
const facts = document.querySelector<HTMLDListElement>("#videoFacts")!;
const heading = document.querySelector<HTMLElement>("#videoHeading")!;
const descriptors = document.querySelector<HTMLFieldSetElement>("#matureReasons")!;
const input = (name: string) => form.elements.namedItem(name) as HTMLInputElement;
const rating = form.elements.namedItem("rating") as HTMLSelectElement;
const preview = document.querySelector<HTMLVideoElement>("#workspacePreview")!;
const previewMessage = document.querySelector<HTMLParagraphElement>("#previewMessage")!;
const editorial = document.querySelector<HTMLSelectElement>("#editorialState")!;
const viewer = document.querySelector<HTMLAnchorElement>("#viewerPage")!;
const links = document.querySelector<HTMLElement>("#workspaceLinks")!;
const start = document.querySelector<HTMLInputElement>("#shareStart")!;
const capture = document.querySelector<HTMLButtonElement>("#captureTime")!;
const viewerLink = document.querySelector<HTMLInputElement>("#workspaceWatch")!;
const embedCode = document.querySelector<HTMLTextAreaElement>("#workspaceEmbed")!;
const copyEmbed = document.querySelector<HTMLButtonElement>("#copyEmbed")!;
const reviewLink = document.querySelector<HTMLInputElement>("#workspaceReview")!;
const copyReview = document.querySelector<HTMLButtonElement>("#copyReview")!;
const emailEmbed = document.querySelector<HTMLDetailsElement>("#emailEmbed")!;
const emailDestination = document.querySelector<HTMLInputElement>("#emailDestination")!;
const emailIncludePoster = document.querySelector<HTMLInputElement>("#emailIncludePoster")!;
const emailGif = document.querySelector<HTMLSelectElement>("#emailGif")!;
const emailHtml = document.querySelector<HTMLTextAreaElement>("#emailEmbedHtml")!;
const copyEmailEmbed = document.querySelector<HTMLButtonElement>("#copyEmailEmbed")!;
const emailGifActions = document.querySelector<HTMLElement>("#emailGifActions")!;
const emailGifLink = document.querySelector<HTMLInputElement>("#emailGifLink")!;
const emailGifDownload = document.querySelector<HTMLAnchorElement>("#emailGifDownload")!;
const copyEmailGifLink = document.querySelector<HTMLButtonElement>("#copyEmailGifLink")!;
const emailEmbedStatus = document.querySelector<HTMLElement>("#emailEmbedStatus")!;
const custom = document.querySelector<HTMLFormElement>("#customLink")!;
const expires = document.querySelector<HTMLElement>("#customExpires")!;
const clearCustom = document.querySelector<HTMLButtonElement>("#clearCustom")!;
const sharingMessage = document.querySelector<HTMLElement>("#sharingMessage")!;
const privacy = document.querySelector<HTMLAnchorElement>("#editVideoPrivacy")!;
const sourcePrivacy = document.querySelector<HTMLAnchorElement>("#restoreSourcePrivacy")!;
const builder = embedBuilder();

const teamPreview = document.body.dataset.teamPreview;
key.value = teamPreview ? sessionMarker : sessionStorage.getItem("cueporchOperator") || "";
const endpoint = "/api/library/work/" + encodeURIComponent(document.body.dataset.work || "");
let info: WorkspaceInfo;
let sharing: ShareLink;
let editorialState: EditorialStatus;
let emailPosterAvailable = false;
let emailDefaultTarget: URL | null = null;
let emailGifs: EmailGif[] = [];
let emailGifAvailable = false;
let emailGifGeneration = 0;
let emailGifCheckedId: string | null = null;
let emailGifUserSelected = false;
let emailChecksStarted = false;

async function call<T>(resource = "", method = "GET", body?: object): Promise<T> {
  const headers = {Authorization: "Bearer " + key.value, "Content-Type": "application/json",
    ...(teamPreview ? {"X-CuePorch-Team": "1"} : {})};
  const response = await fetch(endpoint + resource, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) {
    const html = new DOMParser().parseFromString(await response.text(), "text/html");
    throw new Error(html.querySelector("p")?.textContent || `Request failed (${response.status})`);
  }
  return response.status === 204 ? undefined as T : response.json();
}

const loadAIDrafts = videoAIDrafts(call, () => preview.getAttribute("src"), ({title, description, tags}) => {
  heading.textContent = title;
  input("title").value = title;
  input("description").value = description;
  input("tags").value = tags.join("\n");
});

function contentVisibility() {
  descriptors.hidden = descriptors.disabled = rating.value !== "mature";
}
rating.onchange = contentVisibility;

function show(details: VideoDetails) {
  heading.textContent = details.title;
  const location = document.getElementById("videoLocation")!;
  location.replaceChildren();
  for (const folder of details.folder_path) {
    const link = document.createElement("a");
    link.href = `/operator/library?folder=${encodeURIComponent(folder.id)}`;
    link.textContent = folder.name;
    location.append(" / ", link);
  }
  location.append(" / ", details.title);
  for (const name of ["title", "description", "license", "rating", "panorama"] as const) {
    input(name).value = details[name] || "";
  }
  for (const name of ["tags", "categories"] as const) input(name).value = details[name].join("\n");
  input("embed_pages").value = details.embed_pages.join("\n");
  input("credits").value = details.credits.map(({ name, role }) => role ? `${name} | ${role}` : name).join("\n");
  input("appearances").value = (details.appearances ?? []).join("\n");
  input("realistic_ai").checked = details.realistic_ai;
  input("advertisement").checked = details.advertisement;
  input("allow_viewer_collections").checked = details.allow_viewer_collections ?? true;
  input("allow_public_comments").checked = details.allow_public_comments;
  for (const control of form.querySelectorAll<HTMLInputElement>("[name=content]")) {
    control.checked = details.content.includes(control.value);
  }
  contentVisibility();
  const media = details.media;
  const values = {
    Format: media?.format.toUpperCase(),
    Resolution: media?.width && media.height ? `${media.width} × ${media.height}` : "",
    "File size": media ? `${media.bytes.toLocaleString()} bytes` : "",
    "Frame rate": media?.fps ? `${media.fps} fps` : "",
    "Media color": media?.dynamic_range,
    "Screening copy color": details.playback_dynamic_range,
    Audio: media?.audio || (media?.width ? "No audio stream detected" : ""),
    "Imported projection": details.projection || (media ? "Not specified" : ""),
    Duration: details.duration_seconds === null ? "" : `${details.duration_seconds} seconds`,
    Added: details.added_at ? new Date(details.added_at).toLocaleDateString() : "",
  };
  facts.replaceChildren();
  for (const [label, value] of Object.entries(values)) {
    if (!value) continue;
    const term = document.createElement("dt");
    term.textContent = label;
    const description = document.createElement("dd");
    description.textContent = value;
    facts.append(term, description);
  }
  if (!media) {
    const empty = document.createElement("dd");
    empty.textContent = "A media file has not been recovered for this work.";
    facts.append(empty);
  }
}

function address(path: string) {
  return new URL(path, document.body.dataset.publicUrl || location.origin);
}

let emailPosterGeneration = 0;

function safeEmailUrl(value: string, httpsOnly = false) {
  try {
    const url = new URL(value);
    if (url.protocol !== "http:" && url.protocol !== "https:") return null;
    if (httpsOnly && url.protocol !== "https:") return null;
    if (url.username || url.password) return null;
    return url;
  } catch {
    return null;
  }
}

function emailWatchAddress() {
  const path = sharing?.alias?.path || sharing?.watch || info?.watch;
  if (!path) return null;
  const target = address(path);
  if (sharing?.watch && start.validity.valid && start.valueAsNumber > 0) {
    target.searchParams.set("start", start.value);
  }
  return target;
}

function emailPosterAddress() {
  const uid = document.body.dataset.work;
  return uid ? new URL(`/email-preview/${encodeURIComponent(uid)}/poster`, location.origin) : null;
}

function updateEmailGifActions() {
  const selected = emailGifs.find(gif => gif.id === emailGif.value);
  const ready = Boolean(selected) && emailGifAvailable && emailGifCheckedId === selected!.id;
  emailGifActions.hidden = !ready;
  if (ready && selected) {
    const url = address(selected.path);
    emailGifLink.value = url.href;
    const download = new URL(url.href);
    download.searchParams.set("download", "1");
    emailGifDownload.href = download.href;
    copyEmailGifLink.disabled = false;
  } else {
    emailGifLink.value = "";
    emailGifDownload.removeAttribute("href");
    copyEmailGifLink.disabled = true;
  }
}

function formatGifTime(ms: number) {
  const totalSeconds = Math.max(0, Math.round(ms / 1000));
  const minutes = Math.floor(totalSeconds / 60);
  const seconds = totalSeconds % 60;
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

function gifOptionLabel(gif: EmailGif) {
  return `${formatGifTime(gif.start)} – ${formatGifTime(gif.end)}`;
}

async function loadEmailGifs() {
  emailGifs = [];
  emailGif.replaceChildren(new Option("No animated preview", ""));
  try {
    const result = await call<{gifs: EmailGif[]}>("/email-gifs");
    emailGifs = result.gifs;
    for (const gif of emailGifs) emailGif.append(new Option(gifOptionLabel(gif), gif.id));
  } catch {
    emailGifs = [];
  }
  if (emailChecksStarted && !emailGifUserSelected) void checkEmailPoster();
}

async function checkEmailGif() {
  const selected = emailGifs.find(gif => gif.id === emailGif.value);
  const generation = ++emailGifGeneration;
  emailGifAvailable = false;
  emailGifCheckedId = null;
  emailIncludePoster.disabled = Boolean(selected) || !emailPosterAvailable;
  composeEmail();
  if (!selected) {
    return;
  }
  try {
    const response = await fetch(new URL(selected.path, location.origin), {
      method: "HEAD",
      credentials: "omit",
      cache: "no-store",
      mode: "same-origin",
    });
    if (generation !== emailGifGeneration) return;
    if (response.ok) {
      emailGifAvailable = true;
      emailGifCheckedId = selected.id;
    }
  } catch {
    if (generation !== emailGifGeneration) return;
  }
  if (generation !== emailGifGeneration) return;
  emailIncludePoster.disabled = emailGifAvailable || !emailPosterAvailable;
  composeEmail();
}

function hideEmail() {
  emailEmbed.hidden = true;
  emailHtml.value = "";
  copyEmailEmbed.disabled = true;
  emailEmbedStatus.textContent = "";
  updateEmailGifActions();
}

function composeEmail() {
  const fallback = emailDefaultTarget;
  if (!fallback) {
    hideEmail();
    return;
  }
  emailEmbed.hidden = false;
  updateEmailGifActions();
  const supplied = emailDestination.value.trim();
  const destination = supplied ? safeEmailUrl(supplied, true) : fallback;
  if (!destination) {
    emailHtml.value = "";
    copyEmailEmbed.disabled = true;
    emailEmbedStatus.textContent = "Enter a valid HTTPS destination without credentials.";
    return;
  }
  const selectedGif = emailGifs.find(gif => gif.id === emailGif.value);
  const gifReady = Boolean(selectedGif) && emailGifAvailable && emailGifCheckedId === selectedGif!.id;
  const posterReady = !gifReady && emailPosterAvailable;
  const title = heading.textContent?.trim() || "this video";
  const wrapper = document.createElement("div");
  const linkParagraph = document.createElement("p");
  const link = document.createElement("a");
  link.href = destination.href;
  link.textContent = `Watch ${title}`;
  linkParagraph.append(link);
  wrapper.append(linkParagraph);
  let imageUrl: string | null = null;
  let altText = "";
  let statusText = "Email HTML includes a text link only.";
  if (gifReady && selectedGif) {
    imageUrl = address(selectedGif.path).href;
    altText = `${title} video preview`;
    statusText = "Animated preview is public only while this video remains public.";
  } else if (posterReady && emailIncludePoster.checked) {
    const poster = emailPosterAddress();
    if (poster) {
      imageUrl = address(poster.pathname).href;
      altText = `${title} video poster`;
      statusText = "Public thumbnail is available only while this video remains public.";
    }
  }
  if (!imageUrl) {
    if (selectedGif) {
      statusText = "That animated preview is unavailable. Email HTML includes a text link instead.";
    } else if (!emailPosterAvailable) {
      statusText = "No public thumbnail is available. Email HTML includes a text link only.";
    }
  }
  if (imageUrl) {
    const imageParagraph = document.createElement("p");
    const imageLink = document.createElement("a");
    imageLink.href = destination.href;
    const image = document.createElement("img");
    image.src = imageUrl;
    image.alt = altText;
    imageLink.append(image);
    imageParagraph.append(imageLink);
    wrapper.append(imageParagraph);
  }
  emailHtml.value = wrapper.outerHTML;
  copyEmailEmbed.disabled = false;
  emailEmbedStatus.textContent = statusText;
}

async function checkEmailPoster() {
  const poster = emailPosterAddress();
  const generation = ++emailPosterGeneration;
  emailPosterAvailable = false;
  emailIncludePoster.disabled = true;
  composeEmail();
  if (!poster || !emailDefaultTarget) {
    return;
  }
  try {
    const response = await fetch(poster, {
      method: "HEAD",
      credentials: "omit",
      cache: "no-store",
      mode: "same-origin",
    });
    if (generation !== emailPosterGeneration) return;
    if (response.ok) emailPosterAvailable = true;
  } catch {
    if (generation !== emailPosterGeneration) return;
  }
  if (generation !== emailPosterGeneration) return;
  if (!emailPosterAvailable && !emailGifUserSelected && emailGifs.length > 0 && !emailGif.value) {
    const first = emailGifs[0];
    const gifGeneration = ++emailGifGeneration;
    try {
      const response = await fetch(new URL(first.path, location.origin), {
        method: "HEAD",
        credentials: "omit",
        cache: "no-store",
        mode: "same-origin",
      });
      if (gifGeneration !== emailGifGeneration || generation !== emailPosterGeneration) return;
      if (response.ok) {
        emailGif.value = first.id;
        emailGifAvailable = true;
        emailGifCheckedId = first.id;
      }
    } catch {
      if (gifGeneration !== emailGifGeneration || generation !== emailPosterGeneration) return;
    }
    if (generation !== emailPosterGeneration) return;
  }
  const selected = emailGifs.find(gif => gif.id === emailGif.value);
  const gifReady = Boolean(selected) && emailGifAvailable && emailGifCheckedId === selected!.id;
  emailIncludePoster.disabled = gifReady || !emailPosterAvailable;
  composeEmail();
}

function renderEmail() {
  const target = emailWatchAddress();
  if (!target) {
    emailPosterGeneration++;
    emailGifGeneration++;
    emailDefaultTarget = null;
    emailChecksStarted = false;
    emailPosterAvailable = false;
    emailGifAvailable = false;
    emailGifCheckedId = null;
    hideEmail();
    return;
  }
  const targetChanged = emailDefaultTarget?.href !== target.href;
  emailDefaultTarget = target;
  const previousDefault = emailDestination.dataset.default;
  const current = emailDestination.value.trim();
  if (target.protocol === "http:") {
    if (!current || current === previousDefault) emailDestination.value = "";
  } else {
    if (!current || current === previousDefault) emailDestination.value = target.href;
  }
  emailDestination.dataset.default = target.href;
  emailEmbed.hidden = false;
  if (targetChanged || !emailChecksStarted) {
    emailChecksStarted = true;
    void checkEmailPoster();
  } else {
    composeEmail();
  }
}

function renderLinks() {
  const watch = sharing.alias?.path || sharing.watch || info.watch;
  const embed = sharing.embed_url || info.embed;
  const target = watch ? address(watch) : null;
  if (target && sharing.watch && start.validity.valid && start.valueAsNumber > 0) {
    target.searchParams.set("start", start.value);
  }
  viewer.hidden = !target;
  if (target) viewer.href = target.href;
  viewerLink.value = target?.href || "";
  links.hidden = !target && !embed;
  viewerLink.parentElement!.hidden = !target;
  start.parentElement!.hidden = !sharing.watch;
  document.querySelector<HTMLButtonElement>("#copyWatch")!.hidden = !target;
  capture.hidden = !sharing.watch || preview.hidden;
  builder.show(embed ? address(embed) : null, heading.textContent || "Video player", Boolean(sharing.embed_url));
  renderEmail();
  custom.hidden = !sharing.watch;
  const alias = sharing.alias;
  clearCustom.hidden = !alias;
  expires.hidden = !alias;
  expires.textContent = alias ? (alias.expires
    ? (alias.path ? "Expires " : "Expired ") + new Date(alias.expires * 1000).toLocaleString()
    : "This link has no expiration.") : "";
  document.querySelector<HTMLElement>("#shareUnavailable")!.hidden = Boolean(target || embed);
}

function populateCustom() {
  (custom.elements.namedItem("slug") as HTMLInputElement).value = sharing.alias?.slug || "";
  (custom.elements.namedItem("days") as HTMLSelectElement).value = String(sharing.alias?.days || 0);
  renderLinks();
}

async function loadTeamSharing() {
  const container = document.querySelector<HTMLElement>("#teamVideoPrivacy");
  if (!container) return;
  const fields = sharingFields(container);
  fields.form.inert = true;
  const notice = document.querySelector<HTMLElement>("#teamVideoPrivacyStatus")!;
  const watch = document.querySelector<HTMLInputElement>("#teamVideoWatch")!;
  function render(settings: Sharing) {
    fields.populate(settings);
    watch.value = settings.watch ? address(settings.watch).href : "";
    watch.parentElement!.hidden = !settings.watch;
    notice.textContent = settings.pending ? "Waiting for the configured publication approval." : "";
  }
  try {
    render(await call<Sharing>("/privacy"));
  } catch (error) {
    container.hidden = true;
    notice.textContent = String(error);
    return;
  }
  const groupReady = groupPlayback(
    container, () => call<GroupPlaybackState>("/group-playback"),
    body => call<GroupPlaybackState>("/group-playback", "POST", body),
  );
  fields.form.onsubmit = async event => {
    event.preventDefault();
    fields.save.disabled = true;
    try {
      const updated = await call<Sharing>("/privacy", "PUT", fields.values());
      render(updated);
      if (!updated.pending) notice.textContent = "Video sharing saved.";
      const refreshGroup = await groupReady;
      await refreshGroup();
    } catch (error) {
      notice.textContent = String(error);
    } finally {
      fields.save.disabled = false;
    }
  };
  fields.form.inert = false;
}

async function loadWorkspace() {
  if (teamPreview) {
    editorialState = await call<EditorialStatus>("/editorial-status");
    editorial.value = editorialState.status;
    editorial.disabled = false;
    preview.src = teamPreview;
    preview.hidden = false;
    await loadTeamSharing();
    return;
  }
  const [work, viewerSharing, state, reviews] = await Promise.all([
    call<WorkspaceInfo>(), call<ShareLink>("/share-link"), call<EditorialStatus>("/editorial-status"),
    call<{path: string; enabled: boolean; expires: number}[]>("/review-links"),
  ]);
  info = work;
  sharing = viewerSharing;
  editorialState = state;
  editorial.value = editorialState.status;
  editorial.disabled = false;
  sourcePrivacy.hidden = !info.vimeo_source;
  privacy.hidden = !info.editable_privacy;
  const activeReview = reviews.find((link) => link.enabled && link.expires * 1000 > Date.now());
  copyReview.hidden = reviewLink.parentElement!.hidden = !activeReview;
  reviewLink.value = activeReview ? address(activeReview.path).href : "";
  previewMessage.hidden = Boolean(info.preview);
  if (info.preview) {
    const ticket = await call<{preview: string}>("/ticket", "POST", {sha256: info.preview});
    preview.src = ticket.preview;
    preview.hidden = false;
  } else {
    preview.hidden = true;
  }
  await loadEmailGifs();
  populateCustom();
}

async function load() {
  try {
    show(await call<VideoDetails>("/details"));
    if (!teamPreview) sessionStorage.setItem("cueporchOperator", key.value);
    identify.hidden = true;
    pane.hidden = false;
    status.textContent = "";
    void loadAIDrafts();
    await loadWorkspace();
  } catch (error) {
    status.textContent = String(error);
  }
}

function lines(name: string) {
  return input(name).value.split("\n").map((value) => value.trim()).filter(Boolean);
}

identify.onsubmit = (event) => { event.preventDefault(); void load(); };
form.onsubmit = async (event) => {
  event.preventDefault();
  submit.disabled = true;
  try {
    const body = {
      title: input("title").value,
      description: input("description").value,
      embed_pages: lines("embed_pages"),
      tags: lines("tags"),
      categories: lines("categories"),
      credits: lines("credits").map((value) => {
        const [name, ...role] = value.split("|");
        return {name: name.trim(), role: role.join("|").trim()};
      }),
      license: input("license").value || null,
      rating: rating.value,
      content: new FormData(form).getAll("content"),
      realistic_ai: input("realistic_ai").checked,
      advertisement: input("advertisement").checked,
      allow_viewer_collections: input("allow_viewer_collections").checked,
      allow_public_comments: input("allow_public_comments").checked,
      panorama: input("panorama").value,
      appearances: lines("appearances"),
    };
    show(await call<VideoDetails>("/details", "PUT", body));
    status.textContent = "Video details saved.";
  } catch (error) {
    status.textContent = String(error);
  } finally {
    submit.disabled = false;
  }
};

editorial.onchange = async () => {
  editorial.disabled = true;
  try {
    editorialState = await call<EditorialStatus>("/editorial-status", "PUT", {
      status: editorial.value, version: editorialState.version,
    });
    status.textContent = "Editorial status saved.";
  } catch (error) {
    editorial.value = editorialState.status;
    status.textContent = String(error);
  } finally {
    editorial.disabled = false;
  }
};

start.oninput = renderLinks;
capture.onclick = () => { start.value = preview.currentTime.toFixed(3); renderLinks(); };

function copy(button: HTMLButtonElement, field: HTMLInputElement | HTMLTextAreaElement, message: string) {
  button.onclick = async () => {
    try {
      await navigator.clipboard.writeText(field.value);
      sharingMessage.textContent = message;
    } catch {
      field.select();
      sharingMessage.textContent = "Selected for copying.";
    }
  };
}
copy(document.querySelector<HTMLButtonElement>("#copyWatch")!, viewerLink, "Viewer link copied.");
copy(copyEmbed, embedCode, "Embed code copied.");
copy(copyReview, reviewLink, "Review link copied.");
copyEmailEmbed.onclick = async () => {
  try {
    await navigator.clipboard.writeText(emailHtml.value);
    emailEmbedStatus.textContent = "Email HTML copied.";
  } catch {
    emailHtml.focus();
    emailHtml.select();
    emailEmbedStatus.textContent = "Email HTML selected for copying.";
  }
};
copyEmailGifLink.onclick = async () => {
  if (!emailGifLink.value) return;
  try {
    await navigator.clipboard.writeText(emailGifLink.value);
    emailEmbedStatus.textContent = "GIF link copied.";
  } catch {
    emailGifLink.focus();
    emailGifLink.select();
    emailEmbedStatus.textContent = "GIF link selected for copying.";
  }
};
emailDestination.oninput = composeEmail;
emailIncludePoster.onchange = composeEmail;
emailGif.onchange = () => {
  emailGifUserSelected = true;
  void checkEmailGif();
};

custom.onsubmit = async (event) => {
  event.preventDefault();
  const values = new FormData(custom);
  try {
    sharing = await call<ShareLink>("/share-link", "PUT", {slug: values.get("slug"), days: Number(values.get("days"))});
    populateCustom();
    sharingMessage.textContent = "Custom link saved.";
  } catch (error) {
    sharingMessage.textContent = String(error);
  }
};
clearCustom.onclick = async () => {
  try {
    await call<void>("/share-link", "DELETE");
    sharing = await call<ShareLink>("/share-link");
    populateCustom();
    sharingMessage.textContent = "Custom link removed.";
  } catch (error) {
    sharingMessage.textContent = String(error);
  }
};
if (key.value) void load();
