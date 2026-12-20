import { privateSettings, sharingFields, type Sharing } from "./library_privacy.js";
import { operatorAuthHeaders } from "./team_api.js";

interface UploadContext {
  available(): boolean;
  folder(): string | null;
  folderOptions(select: HTMLSelectElement): void;
  credential(): string;
  defaults(folder: string): Promise<UploadDefaults>;
  reload(): Promise<void>;
}

export interface UploadMetadata {
  rating?: "unrated" | "all" | "mature";
  license?: string | null;
  allow_public_comments?: boolean;
  allow_viewer_collections?: boolean;
  hide_stats?: boolean;
  keep_source?: boolean;
  link_expiry_days?: number;
  auto_caption_language?: string | null;
  embed_preset?: string | null;
  page_preset?: string | null;
  theme_preset?: string | null;
}

export interface AppearancePresets {watch: string[]; embed: string[]; theme: string[]}

interface UploadDefaults extends Sharing {
  upload_metadata?: UploadMetadata;
  appearance_presets?: AppearancePresets;
}

export function uploadMetadataFields(container: HTMLElement) {
  const template = document.querySelector<HTMLTemplateElement>("#uploadMetadataSettings")!;
  container.append(template.content.cloneNode(true));
  const rating = container.querySelector<HTMLSelectElement>("[name=rating]")!;
  const license = container.querySelector<HTMLSelectElement>("[name=license]")!;
  const comments = container.querySelector<HTMLSelectElement>("[name=allow_public_comments]")!;
  const select = (name: string) => container.querySelector<HTMLSelectElement>(`[name=${name}]`)!;
  const collections = select("allow_viewer_collections");
  const retain = select("keep_source");
  const stats = select("hide_stats");
  const expiry = select("link_expiry_days");
  const caption = select("caption_mode");
  const language = container.querySelector<HTMLInputElement>("[name=auto_caption_language]")!;
  const presetFields = {embed_preset: "embed", page_preset: "watch", theme_preset: "theme"} as const;
  const inherit = "inherit";
  const presetValue = (name: string) => "preset:" + name;
  const presetEntries = () => Object.entries(presetFields) as [keyof typeof presetFields, "embed" | "watch" | "theme"][];
  function captionMode() {
    const enabled = caption.value === "language";
    language.closest("label")!.hidden = !enabled;
    language.required = enabled;
  }
  caption.onchange = captionMode;

  function populate(choices: UploadMetadata, defaults?: UploadMetadata, presets?: AppearancePresets) {
    rating.value = choices.rating ?? inherit;
    license.value = choices.license === null ? "" : choices.license ?? inherit;
    comments.value = choices.allow_public_comments === undefined ? inherit : String(choices.allow_public_comments);
    collections.value = choices.allow_viewer_collections === undefined ? inherit : String(choices.allow_viewer_collections);
    retain.value = choices.keep_source === undefined ? inherit : String(choices.keep_source);
    stats.value = choices.hide_stats === undefined ? inherit : String(choices.hide_stats);
    expiry.value = choices.link_expiry_days === undefined ? inherit : String(choices.link_expiry_days);
    caption.value = choices.auto_caption_language === undefined ? inherit : choices.auto_caption_language ? "language" : "off";
    language.value = choices.auto_caption_language ?? "";
    captionMode();
    for (const [key, surface] of presetEntries()) {
      const field = select(key);
      if (presets || !field.options.length) {
        field.replaceChildren(new Option("Use default", inherit), new Option("None", ""),
          ...(presets?.[surface] ?? []).map(name => new Option(name, presetValue(name))));
      }
      if (choices[key] && !Array.from(field.options).some(option => option.value === presetValue(choices[key]!))) {
        field.add(new Option(`${choices[key]} (unavailable)`, presetValue(choices[key]!)));
      }
      field.value = choices[key] === null ? "" : choices[key] ? presetValue(choices[key]!) : inherit;
      field.options[0].textContent = defaults?.[key] ? `Use default (${defaults[key]})` : "Use default";
    }
    if (defaults) {
      for (const [field, defaultValue] of [[rating, defaults.rating ?? "unrated"],
        [license, defaults.license ?? ""], [comments, String(defaults.allow_public_comments ?? true)],
        [collections, String(defaults.allow_viewer_collections ?? true)], [stats, String(defaults.hide_stats ?? false)],
        [retain, String(defaults.keep_source ?? true)], [expiry, String(defaults.link_expiry_days ?? 0)]] as const) {
        const label = Array.from(field.options).find(option => option.value === defaultValue)?.textContent;
        field.options[0].textContent = `Use default (${label})`;
      }
      caption.options[0].textContent = `Use default (${defaults.auto_caption_language ?? "off"})`;
    }
  }
  function values(): UploadMetadata {
    const result: UploadMetadata = {};
    if (rating.value !== inherit) result.rating = rating.value as UploadMetadata["rating"];
    if (license.value !== inherit) result.license = license.value || null;
    if (comments.value !== inherit) result.allow_public_comments = comments.value === "true";
    if (collections.value !== inherit) result.allow_viewer_collections = collections.value === "true";
    if (retain.value !== inherit) result.keep_source = retain.value === "true";
    if (stats.value !== inherit) result.hide_stats = stats.value === "true";
    if (expiry.value !== inherit) result.link_expiry_days = Number(expiry.value);
    if (caption.value !== inherit) result.auto_caption_language = caption.value === "off" ? null : language.value.trim();
    for (const [key] of presetEntries()) {
      const field = select(key);
      if (field.value !== inherit) result[key] = field.value ? field.value.slice("preset:".length) : null;
    }
    return result;
  }
  return {populate, values};
}

interface UploadEntry {
  file: File;
  id: string;
  progress: HTMLProgressElement;
  status: HTMLSpanElement;
  saved: boolean;
  receipt?: UploadReceipt;
}

interface UploadReceipt {
  id: string;
  pending: boolean;
  prepared?: boolean;
  visibility: Sharing["visibility"];
}

export interface UploadFolder {
  id: string;
  name: string;
  parent: string | null;
}

export function folderChoices(select: HTMLSelectElement, folders: UploadFolder[], excluded?: string) {
  select.replaceChildren(new Option("Library", ""));
  function append(parent: string | null, prefix: string) {
    for (const folder of folders) {
      if (folder.parent !== parent || folder.id === excluded) continue;
      const label = prefix + folder.name;
      select.append(new Option(label, folder.id));
      append(folder.id, label + " / ");
    }
  }
  append(null, "");
}

export async function readUploadPrivacy(folder: string, load: (path: string) => Promise<Response>): Promise<UploadDefaults> {
  const defaults = load("/api/library/upload-defaults").then(response => response.json());
  if (!folder) return {...privateSettings, ...await defaults};
  const [actor, policy] = await Promise.all([
    defaults, load(`/api/library/folders/${encodeURIComponent(folder)}/privacy`).then(response => response.json()),
  ]);
  const {settings, has_password, allowed, effective_upload_metadata} = policy;
  const sharing = settings ? {...settings, has_password, allowed, folder_override: true} : actor;
  return {...privateSettings, ...sharing, upload_metadata: {...actor.upload_metadata, ...effective_upload_metadata},
    appearance_presets: actor.appearance_presets};
}

export function uploadLibraryFile(
  file: File, id: string, folder: string, credential: string, options: object | null,
  progress: (value: number | null) => void,
  endpoint = "/api/library/uploads",
  stockAsset?: object,
  metadata?: UploadMetadata,
  prepareOnly = false,
) {
  const data = new FormData();
  data.set("file", file);
  data.set("upload_id", id);
  data.set("folder", folder);
  if (prepareOnly) data.set("prepare_only", "1");
  if (options) data.set("privacy", JSON.stringify(options));
  if (stockAsset) data.set("stock_asset", JSON.stringify(stockAsset));
  if (metadata && Object.keys(metadata).length) data.set("upload_metadata", JSON.stringify(metadata));
  return new Promise<UploadReceipt>((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.upload.onprogress = (event) => {
      if (event.lengthComputable) progress(100 * event.loaded / event.total);
    };
    request.upload.onload = () => progress(null);
    request.onload = () => {
      if (request.status >= 200 && request.status < 300) {
        try {
          resolve(JSON.parse(request.responseText));
        } catch (_error) {
          reject(new Error("The upload response was interrupted. Retry this file."));
        }
        return;
      }
      const page = new DOMParser().parseFromString(request.responseText, "text/html");
      const message = page.querySelector("p")?.textContent?.trim();
      reject(new Error(message || `Upload failed (${request.status}).`));
    };
    request.onerror = () => reject(new Error("Connection lost. Retry this file."));
    request.open("POST", endpoint);
    for (const [name, value] of Object.entries(operatorAuthHeaders(credential, {}, "POST"))) {
      request.setRequestHeader(name, value);
    }
    request.send(data);
  });
}

export function libraryUploader(context: UploadContext) {
  const dialog = document.querySelector<HTMLDialogElement>("#uploadDialog")!;
  const destination = document.querySelector<HTMLSelectElement>("#uploadFolder")!;
  const picker = document.querySelector<HTMLInputElement>("#libraryFiles")!;
  const list = document.querySelector<HTMLUListElement>("#uploadFiles")!;
  const status = document.querySelector<HTMLElement>("#uploadStatus")!;
  const send = document.querySelector<HTMLButtonElement>("#startUpload")!;
  const close = document.querySelector<HTMLButtonElement>("#closeUpload")!;
  const open = document.querySelector<HTMLButtonElement>("#uploadLibrary")!;
  const summary = document.querySelector<HTMLElement>("#uploadVisibility")!;
  const overrides = document.querySelector<HTMLDetailsElement>("#uploadPrivacy")!;
  const fields = sharingFields(document.querySelector<HTMLElement>("#uploadSharingFields")!);
  const metadata = document.querySelector<HTMLDetailsElement>("#uploadMetadata")!;
  const metadataFields = uploadMetadataFields(document.querySelector<HTMLElement>("#uploadMetadataFields")!);
  const entries: UploadEntry[] = [];
  let running = false;
  let defaults: Sharing | null = null;
  let opening = 0;
  fields.save.hidden = true;
  fields.form.onsubmit = (event) => event.preventDefault();

  function updateSend() {
    send.disabled = running || !defaults || entries.every((entry) => entry.saved);
  }

  async function readDestination() {
    const invocation = ++opening;
    defaults = null;
    const folder = destination.value;
    summary.textContent = "Reading upload privacy…";
    overrides.open = false;
    overrides.hidden = true;
    metadata.open = false;
    metadata.hidden = true;
    updateSend();
    try {
      const settings = await context.defaults(folder);
      if (invocation !== opening) return;
      defaults = settings;
      fields.populate(settings);
      metadataFields.populate({}, settings.upload_metadata ?? {}, settings.appearance_presets);
      metadata.hidden = false;
      overrides.hidden = Boolean(settings.folder_override);
      const label = settings.folder_override ? "Folder privacy" : "Video default";
      summary.textContent = `${label}: ${settings.visibility.replace("_", " ")}. Other files are private.`;
    } catch {
      if (invocation !== opening) return;
      fields.populate(privateSettings);
      if (folder) {
        summary.textContent = "This folder’s privacy settings could not load. Reopen Upload or choose another folder.";
      } else {
        defaults = privateSettings;
        overrides.hidden = false;
        summary.textContent = "Your defaults could not load. Files will be added privately unless you choose another setting.";
      }
    } finally {
      updateSend();
    }
  }

  function openUpload() {
    context.folderOptions(destination);
    destination.value = context.folder() || "";
    dialog.showModal();
    void readDestination();
  }

  function enqueue(files: FileList) {
    for (const file of files) {
      const bytes = crypto.getRandomValues(new Uint8Array(16));
      bytes[6] = bytes[6] & 0x0f | 0x40;
      bytes[8] = bytes[8] & 0x3f | 0x80;
      const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
      const id = [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
      const row = document.createElement("li");
      const note = document.createElement("span");
      note.textContent = "Ready";
      const progress = document.createElement("progress");
      progress.setAttribute("aria-label", "Upload progress for " + file.name);
      progress.max = 100;
      progress.value = 0;
      row.append(file.name + " · ", note, progress);
      list.append(row);
      entries.push({ file, id, progress, status: note, saved: false });
    }
    updateSend();
  }

  async function upload(entry: UploadEntry, folder: string, choices?: UploadMetadata) {
    entry.status.textContent = "Uploading...";
    entry.progress.value = 0;
    const path = "/api/library/uploads/" + entry.id;
    const authorization = operatorAuthHeaders(context.credential());
    let poll: number | undefined;
    let active = true;
    async function preparing() {
      try {
        const response = await fetch(path + "/preparation", {credentials: "same-origin", headers: authorization});
        if (!active || !response.ok) return;
        const stage = await response.json();
        if (!active) return;
        const messages: Record<string, string> = {
          receiving: "Verifying transfer...", validating: "Checking file...",
          optimizing: "Optimizing media...", finishing: "Finishing playback copies...",
        };
        entry.status.textContent = messages[stage.phase] || "Preparing for the library...";
        if (typeof stage.percent === "number") {
          entry.progress.value = stage.percent;
          entry.status.textContent += ` ${stage.percent}%`;
        } else {
          entry.progress.removeAttribute("value");
        }
      } catch {
        // The upload request reports its own errors.
      } finally {
        if (active) poll = window.setTimeout(preparing, 500);
      }
    }
    let receipt: UploadReceipt;
    try {
      receipt = entry.receipt ?? await uploadLibraryFile(entry.file, entry.id, folder, context.credential(), null, progress => {
        if (progress === null) {
          entry.progress.removeAttribute("value");
          entry.status.textContent = "Checking file...";
          void preparing();
        } else {
          entry.progress.value = progress;
        }
      }, undefined, undefined, choices, true);
    } finally {
      active = false;
      window.clearTimeout(poll);
    }
    if (!receipt.prepared) return receipt;
    entry.receipt = receipt;
    entry.status.textContent = "Applying sharing settings...";
    if (overrides.open && !fields.form.reportValidity()) {
      throw new Error("Saved privately. Correct the sharing fields, then retry.");
    }
    const privacy = !defaults?.folder_override && overrides.open ? fields.values() : null;
    const released = await fetch(path + "/release", {
      method: "PUT", headers: {...authorization, "Content-Type": "application/json"}, body: JSON.stringify({privacy}),
    });
    if (!released.ok) {
      const body = new DOMParser().parseFromString(await released.text(), "text/html");
      throw new Error("Saved privately. " + (body.querySelector("p")?.textContent || "Review the sharing settings and retry."));
    }
    return released.json() as Promise<UploadReceipt>;
  }

  open.onclick = openUpload;
  destination.onchange = () => { void readDestination(); };
  function clearQueue() {
    opening++;
    entries.length = 0;
    list.replaceChildren();
    status.textContent = "";
    send.textContent = "Upload selected files";
    defaults = null;
    fields.populate(privateSettings);
    updateSend();
  }
  close.onclick = () => {
    clearQueue();
    dialog.close();
  };
  dialog.oncancel = (event) => {
    if (running) event.preventDefault();
    else clearQueue();
  };
  picker.onchange = () => {
    if (picker.files) enqueue(picker.files);
    picker.value = "";
  };

  window.addEventListener("dragover", (event) => {
    if (event.dataTransfer?.types.includes("Files")) event.preventDefault();
  });
  window.addEventListener("drop", (event) => {
    const files = event.dataTransfer?.files;
    if (!files?.length) return;
    event.preventDefault();
    if (!context.available() || running) return;
    if (!dialog.open) {
      if (document.querySelector("dialog[open]")) return;
      openUpload();
    }
    enqueue(files);
  });

  send.onclick = async () => {
    if (!defaults) return;
    if (overrides.open && !fields.form.reportValidity()) return;
    const folder = destination.value;
    if (metadata.open && !Array.from(metadata.querySelectorAll<HTMLInputElement>("input")).every(input => input.reportValidity())) return;
    const choices = metadata.open ? metadataFields.values() : undefined;
    let added = 0;
    running = true;
    send.disabled = close.disabled = picker.disabled = destination.disabled = true;
    status.textContent = "";
    try {
      for (const entry of entries.filter((item) => !item.saved)) {
        try {
          const receipt = await upload(entry, folder, choices);
          entry.saved = true;
          entry.progress.value = 100;
          entry.status.textContent = receipt.pending ? "Added · sharing awaits approval"
            : receipt.visibility === "private" ? "Added privately" : "Added · " + receipt.visibility.replace("_", " ");
          added++;
        } catch (error) {
          entry.progress.value = 0;
          entry.status.textContent = error instanceof Error ? error.message : String(error);
        }
      }
      if (added || entries.some(entry => entry.receipt)) await context.reload();
      const remaining = entries.filter((entry) => !entry.saved).length;
      status.textContent = remaining ? `${remaining} file(s) need attention.` : "All files added.";
      send.textContent = remaining ? "Retry failed files" : "Upload selected files";
    } catch (error) {
      status.textContent = `Files were saved. Reload the library to view them. ${error}`;
    } finally {
      running = false;
      close.disabled = picker.disabled = destination.disabled = false;
      updateSend();
    }
  };
}
