import {folderChoices, libraryUploader, readUploadPrivacy, type UploadFolder} from "./library_upload.js";
import {refreshOperatorAiUsage} from "./operator_navigation.js";
import {activeOperatorCredential, operatorAuthHeaders, persistOperatorCredential, roleLabels, type Role} from "./team_api.js";

interface RecentWork {
  id: string;
  title: string;
  added_at: string | null;
  asset_type: string;
  duration_seconds?: number | null;
  duration_label?: string | null;
  poster_url?: string | null;
  visibility?: string | null;
  source_privacy?: string | null;
  editable_privacy?: boolean;
  transcode_status?: string | null;
  delivery?: { status?: string; route_kind?: string | null } | null;
}
interface Capacity {
  max_upload_bytes: number;
  storage: {
    archive_objects: number; archive_object_bytes: number;
    managed_storage_bytes: number; managed_storage_exempt_bytes: number;
    host_volume_free_bytes: number; host_volume_used_bytes: number; host_volume_total_bytes: number;
  };
  team: {active: number; roles: Record<Role, number>};
  bandwidth: {live_bytes: number; vod_bytes: number; total_bytes: number};
  ai: {completed: number; limit: number | null};
}

const identity = document.querySelector<HTMLFormElement>("#workspaceHomeIdentity")!;
const key = identity.querySelector<HTMLInputElement>("#key")!;
const open = identity.querySelector<HTMLButtonElement>("button")!;
const overview = document.querySelector<HTMLElement>("#workspaceHomeData")!;
const status = document.querySelector<HTMLElement>("#workspaceHomeStatus")!;
const recent = document.querySelector<HTMLUListElement>("#homeRecentWorks")!;
const project = document.querySelector<HTMLFormElement>("#homeCreateProject")!;
const startVideo = project.querySelector<HTMLSelectElement>("select")!;
const format = new Intl.NumberFormat();
let folders: UploadFolder[] = [];
let credential = "";

const checkStorage = document.querySelector<HTMLButtonElement>("#homeCheckStorage")!;
const storageStatus = document.querySelector<HTMLElement>("#homeStorageStatus")!;
const managedStorage = document.querySelector<HTMLElement>("#homeManagedStorage")!;
const uploadCapacity = document.querySelector<HTMLElement>("#homeUploadCapacity")!;
const capacityPanel = document.querySelector<HTMLElement>("#homeCapacity")!;
const teamCapacity = document.querySelector<HTMLElement>("#homeTeamCapacity")!;
const roleCounts = document.querySelector<HTMLDListElement>("#homeRoleCounts")!;
const bandwidthCapacity = document.querySelector<HTMLElement>("#homeBandwidthCapacity")!;
const aiCapacity = document.querySelector<HTMLElement>("#homeAICapacity")!;
let capacityRequest = 0;

function formatBytes(bytes: number): string {
  const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
  let value = bytes;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  const digits = unit === 0 ? 0 : value < 10 ? 2 : value < 100 ? 1 : 0;
  const rounded = Number(value.toFixed(digits));
  return `${format.format(rounded)} ${units[unit]}`;
}

function clearCapacity() {
  ++capacityRequest;
  capacityPanel.hidden = true;
  for (const field of [managedStorage, storageStatus, uploadCapacity, teamCapacity, roleCounts, bandwidthCapacity, aiCapacity]) {
    field.replaceChildren();
  }
}

const currentAccess = () => activeOperatorCredential(key);

async function loadCapacity(access: string) {
  const current = ++capacityRequest;
  checkStorage.disabled = true;
  try {
    const response = await fetch("/api/workspace/capacity", {
      credentials: "same-origin",
      headers: operatorAuthHeaders(access),
    });
    if (currentAccess() !== access || current !== capacityRequest) return;
    if (response.status === 403) {
      clearCapacity();
      return;
    }
    if (!response.ok) throw new Error("Could not read workspace capacity.");
    const {storage, max_upload_bytes, team, bandwidth, ai}: Capacity = await response.json();
    if (currentAccess() !== access || current !== capacityRequest) return;
    const objects = storage.archive_objects;
    managedStorage.textContent = `Managed storage: ${formatBytes(storage.managed_storage_bytes)} · `
      + `${formatBytes(storage.managed_storage_exempt_bytes)} exempt.`;
    const archivePart = objects === 0
      ? "Archive: empty (0 B)."
      : `Archive: ${format.format(objects)} object${objects === 1 ? "" : "s"} (${formatBytes(storage.archive_object_bytes)}).`;
    storageStatus.textContent = `${archivePart} Host disk free: ${formatBytes(storage.host_volume_free_bytes)}. `
      + `Host volume used: ${formatBytes(storage.host_volume_used_bytes)} of ${formatBytes(storage.host_volume_total_bytes)}.`;
    uploadCapacity.textContent = `Configured Library upload limit: ${formatBytes(max_upload_bytes)} per file.`;
    teamCapacity.textContent = `${format.format(team.active)} active team account${team.active === 1 ? "" : "s"}.`;
    roleCounts.replaceChildren(...(Object.keys(roleLabels) as Role[]).map(role => {
      const group = document.createElement("div");
      const title = document.createElement("dt");
      const value = document.createElement("dd");
      title.textContent = roleLabels[role];
      value.textContent = format.format(team.roles[role]);
      group.append(title, value);
      return group;
    }));
    bandwidthCapacity.textContent = `${formatBytes(bandwidth.total_bytes)} served · Live ${formatBytes(bandwidth.live_bytes)} `
      + `· On demand ${formatBytes(bandwidth.vod_bytes)}`;
    const used = format.format(ai.completed);
    aiCapacity.textContent = ai.limit === null
      ? `${used} completed results. No workspace limit.`
      : `${used} of ${format.format(ai.limit)} results used. ${format.format(Math.max(0, ai.limit - ai.completed))} available.`;
    const wasHidden = capacityPanel.hidden;
    capacityPanel.hidden = false;
    if (wasHidden && location.hash === "#homeCapacityHeading") capacityPanel.scrollIntoView();
  } catch (error) {
    if (currentAccess() === access && current === capacityRequest) {
      status.textContent = error instanceof Error ? error.message : "Could not read workspace capacity.";
    }
  } finally {
    if (current === capacityRequest) checkStorage.disabled = false;
  }
}

checkStorage.onclick = () => void loadCapacity(currentAccess());

async function load(path: string, access: string, filters?: object) {
  const method = filters ? "POST" : "GET";
  const response = await fetch(path, {
    method,
    credentials: "same-origin",
    headers: operatorAuthHeaders(access, {"Content-Type": "application/json"}, method),
    body: filters ? JSON.stringify(filters) : undefined,
  });
  if (response.status === 403) throw new Error("Open the workspace with an Administrator session or operator credential.");
  if (!response.ok) throw new Error("Could not load the workspace overview.");
  return response;
}

function formatDuration(seconds?: number | null): string {
  if (typeof seconds !== "number" || !Number.isFinite(seconds) || seconds < 0) return "";
  return `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, "0")}`;
}

function privacyLabel(work: RecentWork): string {
  const raw = work.editable_privacy ? (work.visibility || "private") : (work.visibility || work.source_privacy || "private");
  if (raw === "embed_only") return "Embed only";
  return raw[0].toUpperCase() + raw.slice(1);
}

function privacyBadgeClass(label: string): string {
  const lower = label.trim().toLowerCase();
  if (lower === "public" || lower === "anybody") return "studio-badge studio-badge-public";
  if (lower === "password") return "studio-badge studio-badge-password";
  if (lower === "unlisted") return "studio-badge studio-badge-unlisted";
  return "studio-badge studio-badge-private";
}

function gallery(works: RecentWork[]) {
  works.sort((a, b) => (b.added_at ?? "").localeCompare(a.added_at ?? "") || a.title.localeCompare(b.title));
  recent.replaceChildren(...works.slice(0, 6).map(work => {
    const item = document.createElement("li");
    item.className = "studio-home-work-card";
    const thumbLink = document.createElement("a");
    thumbLink.className = "studio-thumb-wrap";
    thumbLink.href = "/operator/videos/" + encodeURIComponent(work.id);
    thumbLink.tabIndex = -1;
    thumbLink.setAttribute("aria-hidden", "true");
    const fallback = document.createElement("div");
    fallback.className = "studio-thumb-fallback";
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("width", "26");
    svg.setAttribute("height", "26");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.7");
    if (work.asset_type === "video") {
      const poly = document.createElementNS("http://www.w3.org/2000/svg", "polygon");
      poly.setAttribute("points", "8 5 19 12 8 19 8 5");
      poly.setAttribute("fill", "currentColor");
      poly.setAttribute("stroke", "none");
      svg.append(poly);
    } else {
      const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
      rect.setAttribute("x", "5");
      rect.setAttribute("y", "3");
      rect.setAttribute("width", "14");
      rect.setAttribute("height", "18");
      rect.setAttribute("rx", "2");
      svg.append(rect);
    }
    fallback.append(svg);
    if (work.poster_url) {
      const img = document.createElement("img");
      img.className = "studio-thumb-img";
      img.src = work.poster_url;
      img.alt = "";
      img.loading = "lazy";
      fallback.hidden = true;
      img.onerror = () => {
        img.hidden = true;
        fallback.hidden = false;
      };
      thumbLink.append(img);
    }
    thumbLink.append(fallback);
    const dur = work.duration_label || formatDuration(work.duration_seconds);
    if (dur) {
      const pill = document.createElement("span");
      pill.className = "studio-duration-pill";
      pill.textContent = dur;
      thumbLink.append(pill);
    }
    const body = document.createElement("div");
    body.className = "studio-home-work-body";
    const link = document.createElement("a");
    link.className = "studio-home-work-title";
    link.href = "/operator/videos/" + encodeURIComponent(work.id);
    link.textContent = work.title;
    const meta = document.createElement("div");
    meta.className = "studio-home-work-meta";
    const pText = privacyLabel(work);
    const badge = document.createElement("span");
    badge.className = privacyBadgeClass(pText);
    badge.textContent = pText;
    const links = document.createElement("div");
    links.className = "studio-home-work-links";
    if (work.delivery?.route_kind) {
      const watch = document.createElement("a");
      watch.href = "/watch/" + work.delivery.route_kind + "/" + work.id;
      watch.textContent = "Watch";
      links.append(watch);
    }
    const edit = document.createElement("a");
    edit.href = "/operator/videos/" + encodeURIComponent(work.id);
    edit.textContent = "Edit";
    links.append(edit);
    meta.append(badge, links);
    body.append(link, meta);
    item.append(thumbLink, body);
    return item;
  }));
  document.querySelector<HTMLElement>("#homeNoRecent")!.hidden = Boolean(works.length);
  const videos = works.filter(work => work.asset_type === "video");
  startVideo.replaceChildren(...videos.map(work => new Option(work.title, work.id)));
  project.hidden = !videos.length;
}

async function refresh() {
  const access = currentAccess();
  if (!access || open.disabled) return;
  open.disabled = true;
  clearCapacity();
  overview.hidden = true;
  status.textContent = "Loading workspace…";
  try {
    const [works, nextFolders, report] = await Promise.all([
      load("/api/library", access).then(response => response.json()),
      load("/api/library/folders", access).then(response => response.json()),
      load("/api/analytics/date-report", access, {}).then(response => response.json()),
    ]);
    if (currentAccess() !== access) return;
    gallery(works);
    folders = nextFolders;
    for (const [field, name] of [["homeViews", "views"], ["homeImpressions", "impressions"], ["homeUniqueViewers", "unique_viewers"]]) {
      document.getElementById(field)!.textContent = format.format(report.totals[name]);
    }
    credential = access;
    persistOperatorCredential(credential);
    void refreshOperatorAiUsage();
    overview.hidden = false;
    status.textContent = "";
    void loadCapacity(access);
  } catch (error) {
    if (currentAccess() === access) status.textContent = error instanceof Error ? error.message : "Could not load the workspace overview.";
  } finally {
    open.disabled = false;
  }
}

identity.onsubmit = event => { event.preventDefault(); void refresh(); };
key.addEventListener("input", () => { overview.hidden = true; status.textContent = ""; clearCapacity(); });
project.onsubmit = event => {
  event.preventDefault();
  if (startVideo.value) location.assign(`/operator/videos/${encodeURIComponent(startVideo.value)}/timeline`);
};
document.querySelector<HTMLButtonElement>("#homeCreateUpload")!.onclick =
  () => document.querySelector<HTMLButtonElement>("#uploadLibrary")!.click();

libraryUploader({
  available: () => !overview.hidden,
  folder: () => null,
  folderOptions: select => folderChoices(select, folders),
  credential: () => credential,
  defaults: folder => readUploadPrivacy(folder, path => load(path, credential)),
  reload: async () => gallery(await (await load("/api/library", credential)).json()),
});

if (currentAccess()) void refresh();
