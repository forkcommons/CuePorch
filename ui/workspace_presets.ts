import {sessionMarker} from "./team_api.js";
import {refreshTeamNavigation} from "./operator_navigation.js";

type Kind = "embed" | "watch" | "theme" | "registration" | "review" | "upload";
type Settings = Record<string, unknown>;
interface Preset {
  id: string;
  kind: Kind;
  name: string;
  settings: Settings;
  revision: string;
  workspace_default: boolean;
  requires_new_password: boolean;
  created: number;
  updated: number;
}
interface PresetList {presets: Preset[]; kinds: Kind[]; defaults: Record<string, string>}
interface WorkItem {id: string; title: string; asset_type?: string}
interface FolderItem {id: string; name: string}

const kinds: Kind[] = ["embed", "watch", "theme", "registration", "review", "upload"];
const kindLabels: Record<Kind, string> = {
  embed: "Embed appearance",
  watch: "Watch page",
  theme: "Page theme",
  registration: "Registration",
  review: "Review link",
  upload: "Upload defaults",
};
const kindExamples: Record<Kind, string> = {
  embed: '{"theme":"dark","background":"#101820","text":"#f5f5ee","show_title":false}',
  watch: '{"theme":"dark","background":"#101820","text":"#f5f5ee","show_title":true}',
  theme: '{"theme":"dark","background":"#101820","text":"#f5f5ee"}',
  registration: '{"enabled":true,"heading":"Register to watch","first_name":"optional","last_name":"optional"}',
  review: '{"auto_create":true,"allow_versions":false,"allow_comment":true,"dark":false}',
  upload: '{"visibility":"private","embed":"disabled","domains":[],"download":false}',
};

const access = document.querySelector<HTMLFormElement>("#presetAccess")!;
const status = document.querySelector<HTMLElement>("#presetStatus")!;
const manager = document.querySelector<HTMLElement>("#presetManager")!;
const filter = document.querySelector<HTMLSelectElement>("#presetKindFilter")!;
const list = document.querySelector<HTMLElement>("#presetList")!;
const editor = document.querySelector<HTMLFormElement>("#presetEditor")!;
const editorHeading = document.querySelector<HTMLElement>("#presetEditorHeading")!;
const kind = document.querySelector<HTMLSelectElement>("#presetKind")!;
const name = document.querySelector<HTMLInputElement>("#presetName")!;
const settings = document.querySelector<HTMLTextAreaElement>("#presetSettings")!;
const settingsHelp = document.querySelector<HTMLElement>("#presetSettingsHelp")!;
const requiresPassword = document.querySelector<HTMLInputElement>("#presetRequiresPassword")!;
const saveButton = document.querySelector<HTMLButtonElement>("#presetSaveButton")!;
const cancelEdit = document.querySelector<HTMLButtonElement>("#presetCancelEdit")!;
const newPassword = document.querySelector<HTMLInputElement>("#presetNewPassword")!;
const applyForm = document.querySelector<HTMLFormElement>("#presetApplyForm")!;
const applyHeading = document.querySelector<HTMLElement>("#presetApplyHeading")!;
const applyScope = document.querySelector<HTMLSelectElement>("#presetApplyScope")!;
const applyWork = document.querySelector<HTMLSelectElement>("#presetApplyWork")!;
const applyFolder = document.querySelector<HTMLSelectElement>("#presetApplyFolder")!;
const applyWorkLabel = document.querySelector<HTMLElement>("#presetApplyWorkLabel")!;
const applyFolderLabel = document.querySelector<HTMLElement>("#presetApplyFolderLabel")!;
const cancelApply = document.querySelector<HTMLButtonElement>("#presetCancelApply")!;
const importForm = document.querySelector<HTMLFormElement>("#presetImportForm")!;
const importFile = document.querySelector<HTMLInputElement>("#presetImportFile")!;
const importPassword = document.querySelector<HTMLInputElement>("#presetImportPassword")!;
const importReplace = document.querySelector<HTMLInputElement>("#presetImportReplace")!;

let credential = sessionStorage.getItem("cueporchOperator") || sessionMarker;
let presets: Preset[] = [];
let editing: Preset | null = null;
let applying: Preset | null = null;
let works: WorkItem[] = [];
let folders: FolderItem[] = [];

class RequestError extends Error {
  constructor(readonly status: number, message: string) { super(message); }
}

async function request(path: string, method = "GET", body?: object): Promise<Response> {
  const headers: Record<string, string> = {};
  if (credential) headers.Authorization = "Bearer " + credential;
  if (method !== "GET") {
    if (body !== undefined) headers["Content-Type"] = "application/json";
    headers["X-CuePorch-Team"] = "1";
  }
  const response = await fetch(path, {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    const page = new DOMParser().parseFromString(await response.text(), "text/html");
    throw new RequestError(response.status,
      page.querySelector("p")?.textContent || `Preset request failed (${response.status}).`);
  }
  return response;
}

function fail(error: unknown) {
  status.textContent = error instanceof Error ? error.message : String(error);
}

function fillKinds() {
  for (const value of kinds) {
    filter.add(new Option(kindLabels[value], value));
    kind.add(new Option(kindLabels[value], value));
  }
  updateExample();
}

function updateExample() {
  const value = kind.value as Kind;
  settings.placeholder = kindExamples[value] || "";
  settingsHelp.textContent = "Enter a JSON settings object for " + (kindLabels[value] || "the selected preset kind") + ". Example: " + (kindExamples[value] || "{}");
}

function updateTargets() {
  const currentWork = applyWork.value;
  const currentFolder = applyFolder.value;
  const videos = works.filter(work => !work.asset_type || work.asset_type === "video");
  applyWork.replaceChildren(new Option(videos.length ? "Choose a video" : "No videos found", ""),
    ...videos.map(work => new Option(work.title || work.id, work.id)));
  if (videos.some(work => work.id === currentWork)) applyWork.value = currentWork;
  applyFolder.replaceChildren(new Option(folders.length ? "Choose a folder" : "No folders found", ""),
    ...folders.map(folder => new Option(folder.name, folder.id)));
  if (folders.some(folder => folder.id === currentFolder)) applyFolder.value = currentFolder;
}

async function loadTargets() {
  try {
    const [workResponse, folderResponse] = await Promise.all([
      request("/api/library"), request("/api/library/folders"),
    ]);
    works = await workResponse.json() as WorkItem[];
    folders = await folderResponse.json() as FolderItem[];
  } catch {
    works = [];
    folders = [];
  }
  updateTargets();
}

function render() {
  const selected = filter.value;
  const visible = presets.filter(preset => !selected || preset.kind === selected);
  list.replaceChildren();
  if (!visible.length) {
    const empty = document.createElement("p");
    empty.setAttribute("role", "listitem");
    empty.textContent = "No presets saved for this kind.";
    list.append(empty);
    return;
  }
  for (const preset of visible) {
    const item = document.createElement("article");
    item.dataset.id = preset.id;
    item.dataset.kind = preset.kind;
    item.setAttribute("role", "listitem");
    const heading = document.createElement("h3");
    heading.textContent = preset.name;
    heading.id = "preset-" + preset.id;
    item.setAttribute("aria-labelledby", heading.id);
    const meta = document.createElement("p");
    meta.textContent = kindLabels[preset.kind]
      + (preset.workspace_default ? " · Workspace default" : "")
      + (preset.requires_new_password ? " · Password protected" : "");
    const preview = document.createElement("pre");
    preview.tabIndex = 0;
    preview.textContent = JSON.stringify(preset.settings, null, 2);
    const actions = document.createElement("div");
    actions.className = "preset-actions";
    for (const [action, label] of [
      ["edit", "Edit"], ["duplicate", "Duplicate"], ["default", "Set as default"],
      ["apply", "Apply"], ["export", "Export"], ["delete", "Delete"],
    ]) {
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.action = action;
      button.textContent = label;
      button.setAttribute("aria-label", `${label}: ${preset.name}`);
      if (action === "default" && preset.workspace_default) button.disabled = true;
      actions.append(button);
    }
    item.append(heading, meta, preview, actions);
    list.append(item);
  }
}

async function load() {
  const response = await request("/api/presets");
  const data = await response.json() as PresetList;
  presets = data.presets || [];
  render();
  manager.hidden = false;
  access.hidden = true;
  void loadTargets();
}

function resetEditor() {
  editing = null;
  editorHeading.textContent = "Create a preset";
  kind.disabled = false;
  name.value = "";
  settings.value = "";
  requiresPassword.checked = false;
  saveButton.textContent = "Create preset";
  cancelEdit.hidden = true;
  updateExample();
}

function editPreset(preset: Preset) {
  editing = preset;
  editorHeading.textContent = "Edit preset";
  kind.value = preset.kind;
  kind.disabled = true;
  name.value = preset.name;
  settings.value = JSON.stringify(preset.settings, null, 2);
  requiresPassword.checked = preset.requires_new_password;
  saveButton.textContent = "Save preset";
  cancelEdit.hidden = false;
  updateExample();
  editor.scrollIntoView({block: "nearest"});
}

function openApply(preset: Preset) {
  applying = preset;
  applyHeading.textContent = "Apply " + preset.name;
  applyScope.value = "work";
  syncApplyScope();
  applyForm.hidden = false;
  void loadTargets();
  applyForm.scrollIntoView({block: "nearest"});
}

function syncApplyScope() {
  const folder = applyScope.value === "folder";
  applyWorkLabel.hidden = folder;
  applyWork.hidden = folder;
  applyFolderLabel.hidden = !folder;
  applyFolder.hidden = !folder;
}

async function duplicatePreset(preset: Preset) {
  await request(`/api/presets/${encodeURIComponent(preset.id)}/duplicate`, "POST",
    {revision: preset.revision});
  await load();
  status.textContent = "Preset duplicated.";
}

async function setDefault(preset: Preset) {
  const body: Record<string, unknown> = {revision: preset.revision};
  if (newPassword.value) body.password = newPassword.value;
  await request(`/api/presets/${encodeURIComponent(preset.id)}/default`, "POST", body);
  await load();
  status.textContent = "Workspace default updated.";
}

async function exportPreset(preset: Preset) {
  const response = await request(`/api/presets/${encodeURIComponent(preset.id)}/export`);
  const url = URL.createObjectURL(await response.blob());
  const link = document.createElement("a");
  link.href = url;
  link.download = "cueporch-" + preset.kind + "-" + preset.name.replace(/[^a-z0-9._-]+/gi, "-") + ".json";
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  status.textContent = "Preset exported.";
}

async function deletePreset(preset: Preset) {
  await request(`/api/presets/${encodeURIComponent(preset.id)}`, "DELETE",
    {revision: preset.revision});
  if (editing?.id === preset.id) resetEditor();
  if (applying?.id === preset.id) {
    applying = null;
    applyForm.hidden = true;
  }
  await load();
  status.textContent = "Preset deleted.";
}

async function handleAction(action: string, preset: Preset) {
  try {
    if (action === "edit") editPreset(preset);
    else if (action === "duplicate") await duplicatePreset(preset);
    else if (action === "default") await setDefault(preset);
    else if (action === "apply") openApply(preset);
    else if (action === "export") await exportPreset(preset);
    else if (action === "delete") await deletePreset(preset);
  } catch (error) { fail(error); }
}

fillKinds();
resetEditor();
updateTargets();

access.onsubmit = async event => {
  event.preventDefault();
  credential = access.querySelector("input")!.value;
  try {
    await load();
    sessionStorage.setItem("cueporchOperator", credential);
    status.textContent = "";
    void refreshTeamNavigation();
  } catch (error) {
    fail(error);
  }
};
filter.onchange = render;
kind.onchange = updateExample;
list.onclick = event => {
  const button = (event.target as HTMLElement).closest<HTMLButtonElement>("button[data-action]");
  if (!button) return;
  const item = button.closest<HTMLElement>("[data-id]");
  const preset = presets.find(candidate => candidate.id === item?.dataset.id);
  if (!preset) return;
  void handleAction(button.dataset.action || "", preset);
};
editor.onsubmit = async event => {
  event.preventDefault();
  let parsed: unknown;
  try {
    parsed = JSON.parse(settings.value);
  } catch {
    status.textContent = "Enter preset settings as valid JSON.";
    return;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    status.textContent = "Preset settings must be a JSON object.";
    return;
  }
  const body: Record<string, unknown> = {kind: kind.value, name: name.value, settings: parsed};
  if (kind.value === "review" || kind.value === "upload") {
    body.requires_new_password = requiresPassword.checked;
  }
  if (!editing) {
    try {
      await request("/api/presets", "POST", body);
      await load();
      resetEditor();
      status.textContent = "Preset created.";
    } catch (error) { fail(error); }
    return;
  }
  body.revision = editing.revision;
  if (newPassword.value) body.password = newPassword.value;
  try {
    await request(`/api/presets/${encodeURIComponent(editing.id)}`, "PUT", body);
    await load();
    resetEditor();
    status.textContent = "Preset saved.";
  } catch (error) { fail(error); }
};
cancelEdit.onclick = resetEditor;
applyScope.onchange = syncApplyScope;
applyForm.onsubmit = async event => {
  event.preventDefault();
  if (!applying) return;
  const target = applyScope.value === "folder" ? applyFolder.value : applyWork.value;
  if (!target) {
    status.textContent = "Choose a video or folder to apply this preset.";
    return;
  }
  const body: Record<string, unknown> = {
    revision: applying.revision, scope: applyScope.value, target,
  };
  if (newPassword.value) body.password = newPassword.value;
  try {
    await request(`/api/presets/${encodeURIComponent(applying.id)}/apply`, "POST", body);
    await load();
    applying = null;
    applyForm.hidden = true;
    status.textContent = "Preset applied.";
  } catch (error) { fail(error); }
};
cancelApply.onclick = () => {
  applying = null;
  applyForm.hidden = true;
};
importForm.onsubmit = async event => {
  event.preventDefault();
  const chosen = importFile.files?.[0];
  if (!chosen) {
    status.textContent = "Choose a preset file.";
    return;
  }
  if (chosen.size > 12 * 1024 ** 2 + 16384) {
    status.textContent = "The preset file is too large.";
    return;
  }
  let bundle: Record<string, unknown>;
  try {
    const parsed: unknown = JSON.parse(await chosen.text());
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) throw new Error();
    bundle = parsed as Record<string, unknown>;
  } catch {
    status.textContent = "Choose a readable CuePorch preset file.";
    return;
  }
  const body: Record<string, unknown> = {...bundle, replace: importReplace.checked};
  if (importPassword.value) body.password = importPassword.value;
  try {
    await request("/api/presets/import", "POST", body);
    importForm.reset();
    await load();
    status.textContent = "Preset imported.";
  } catch (error) { fail(error); }
};

if (credential) void load().catch(() => { access.hidden = false; });
else access.hidden = false;
