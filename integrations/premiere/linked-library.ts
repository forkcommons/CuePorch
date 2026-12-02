import type { PremiereHost } from "./host-types";

type SaveFile = {
  name: string;
  nativePath: string;
  getMetadata(): Promise<{ size: number }>;
  read(options: { format: symbol }): Promise<ArrayBuffer>;
  write(data: ArrayBuffer, options: { format: symbol }): Promise<number>;
};
type Storage = {
  formats: { binary: symbol };
  localFileSystem: {
    getFolder(): Promise<{ createFile(name: string, options: { overwrite: false }): Promise<SaveFile> } | null | undefined>;
    getFileForOpening(options: { types: string[] }): Promise<SaveFile | null | undefined>;
  };
};
type Entry = { id: string; title: string; current: string; replace: boolean };
const MAX_BYTES = 128 * 1024 * 1024;

function comparablePath(value: string): string {
  const normalized = value.replace(/\\/g, "/");
  return /^(?:[a-z]:|\/\/)/i.test(normalized) ? normalized.toLowerCase() : normalized;
}

export function bindLinkedLibrary(host: PremiereHost, storage: Storage, outputName: (title: string) => string) {
  const element = <T extends HTMLElement>(id: string) => document.getElementById(id)! as T;
  const workspace = element<HTMLInputElement>("workspaceOrigin");
  const code = element<HTMLInputElement>("workspaceCode");
  const search = element<HTMLInputElement>("librarySearch");
  const list = element<HTMLSelectElement>("linkedVideos");
  const connect = element<HTMLButtonElement>("linkWorkspace");
  const unlink = element<HTMLButtonElement>("unlinkWorkspace");
  const find = element<HTMLButtonElement>("findVideos");
  const download = element<HTMLButtonElement>("insertVideo");
  const replace = element<HTMLButtonElement>("replaceVideo");
  const status = element<HTMLElement>("linkedStatus");
  let origin = "", token = "", busy = false;
  let entries: Entry[] = [];

  const selected = () => entries.find(entry => entry.id === list.value);

  function controls() {
    connect.disabled = busy;
    unlink.disabled = find.disabled = !token || busy;
    download.disabled = busy || !selected();
    replace.disabled = busy || !selected()?.replace;
  }

  function disconnect() {
    origin = token = "";
    entries = [];
    list.textContent = "";
  }

  async function run(work: () => Promise<void>) {
    if (busy) return;
    busy = true;
    controls();
    try {
      await work();
    } catch (error) {
      status.textContent = error instanceof Error ? error.message : "The workspace request failed.";
    } finally {
      busy = false;
      controls();
    }
  }

  async function request(path: string, method = "GET", body?: FormData) {
    if (!token) throw new Error("Link the workspace first.");
    const response = await fetch(origin + "/api/integrations/premiere" + path, {
      method, body, redirect: "error", credentials: "omit",
      headers: { Authorization: "Bearer " + token },
    });
    if (response.status === 401) {
      disconnect();
      throw new Error("This link expired or was revoked. Create a new link code.");
    }
    if (response.status === 409) throw new Error("This video changed. Search again before continuing.");
    if (!response.ok) throw new Error(`The workspace refused the request (${response.status}).`);
    return response;
  }

  async function load() {
    const response = await request("/videos?q=" + encodeURIComponent(search.value));
    entries = (await response.json()).videos;
    list.textContent = "";
    for (const entry of entries) {
      const option = document.createElement("option");
      option.value = entry.id;
      option.textContent = entry.title;
      list.appendChild(option);
    }
    status.textContent = entries.length ? "Choose a video." : "No matching Library videos.";
  }

  connect.addEventListener("click", () => void run(async () => {
    const site = new URL(workspace.value.trim());
    if (!(site.protocol === "https:" || (site.protocol === "http:" && ["localhost", "127.0.0.1", "[::1]"].includes(site.hostname)))
        || site.username || site.password || site.search || site.hash || site.pathname !== "/") {
      throw new Error("Enter the HTTPS workspace origin.");
    }
    const value = code.value.trim();
    code.value = "";
    if (!/^cp_premiere_[A-Za-z0-9_-]{43}$/.test(value)) throw new Error("Paste a current Premiere link code.");
    disconnect();
    origin = site.origin;
    token = value;
    try {
      await load();
    } catch (error) {
      disconnect();
      throw error;
    }
  }));
  unlink.addEventListener("click", () => void run(async () => {
    await request("/link", "DELETE");
    disconnect();
    status.textContent = "Workspace unlinked.";
  }));
  find.addEventListener("click", () => void run(load));
  list.addEventListener("change", controls);
  download.addEventListener("click", () => void run(async () => {
    const entry = selected();
    if (!entry) return;
    const project = await host.Project.getActiveProject();
    const sequence = await project?.getActiveSequence();
    if (!project || !sequence) throw new Error("Open a sequence in Premiere first.");
    const folder = await storage.localFileSystem.getFolder();
    if (!folder) return;
    status.textContent = "Downloading the Library video…";
    const response = await request(`/videos/${encodeURIComponent(entry.id)}/media?current=${encodeURIComponent(entry.current)}`);
    const size = Number(response.headers.get("Content-Length"));
    if (!(size > 0 && size <= MAX_BYTES)) throw new Error("This panel can import MP4 copies up to 128 MB.");
    const data = await response.arrayBuffer();
    if (data.byteLength !== size) throw new Error("The download was incomplete.");
    const file = await folder.createFile(outputName(entry.title), { overwrite: false });
    await file.write(data, { format: storage.formats.binary });

    const active = await host.Project.getActiveProject();
    const current = await active?.getActiveSequence();
    if (active?.guid.toString() !== project.guid.toString() || current?.guid.toString() !== sequence.guid.toString()) {
      throw new Error("The active sequence changed. The MP4 was saved to your chosen folder.");
    }
    const target = await project.getInsertionBin() ?? await project.getRootItem();
    if (!await project.importFiles([file.nativePath], true, target, false)) {
      throw new Error("Premiere could not import the saved MP4.");
    }
    const items = await host.FolderItem.cast(target).getItems();
    const candidates = items.filter(item => item.name === file.name || item.name === file.name.slice(0, -4));
    const path = comparablePath(file.nativePath);
    let imported: (typeof candidates)[number] | undefined;
    for (const item of candidates) {
      const clip = host.ClipProjectItem.cast(item);
      if (comparablePath(await clip.getMediaFilePath()) === path) {
        imported = item;
        break;
      }
    }
    if (!imported) {
      throw new Error("The MP4 was imported. Locate it in the project bin to add it to the timeline.");
    }
    const at = await sequence.getPlayerPosition();
    const editor = host.SequenceEditor.getEditor(sequence);
    let inserted = false;
    project.lockedAccess(() => {
      inserted = project.executeTransaction(compound => {
        compound.addAction(editor.createInsertProjectItemAction(imported, at, 0, 0, true));
      }, "Insert CuePorch video");
    });
    if (!inserted) throw new Error("The MP4 was imported. Premiere could not insert it on the timeline.");
    status.textContent = "Library video inserted at the playhead.";
  }));
  replace.addEventListener("click", () => void run(async () => {
    const entry = selected();
    if (!entry?.replace) return;
    const file = await storage.localFileSystem.getFileForOpening({ types: ["mp4"] });
    if (!file) return;
    const {size} = await file.getMetadata();
    if (!(size > 0 && size <= MAX_BYTES) || !/\.mp4$/i.test(file.name)) {
      throw new Error("Choose an MP4 up to 128 MB.");
    }
    const data = await file.read({ format: storage.formats.binary });
    if (data.byteLength !== size) throw new Error("The local file changed during upload preparation.");
    const body = new FormData();
    body.append("current", entry.current);
    body.append("video", new Blob([data], { type: "video/mp4" }), file.name);
    status.textContent = "Uploading the replacement cut…";
    const response = await request(`/videos/${encodeURIComponent(entry.id)}/replace`, "POST", body);
    entry.current = (await response.json()).current;
    status.textContent = "Replacement saved as a new Library version.";
  }));
  controls();
}
