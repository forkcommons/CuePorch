declare function require(name: string): unknown;

interface UxpFileMetadata {
  size: number;
}

interface UxpFile {
  isFile: boolean;
  nativePath: string;
  name: string;
  getMetadata(): Promise<UxpFileMetadata>;
  read(): Promise<string>;
  read(options: { format: symbol }): Promise<ArrayBuffer>;
  write(data: ArrayBuffer, options: { format: symbol }): Promise<number>;
}

interface UxpFolder {
  nativePath: string;
  getEntry(name: string): Promise<UxpFile>;
  createFile(name: string, options: { overwrite: false }): Promise<UxpFile>;
  renameEntry(file: UxpFile, name: string, options: { overwrite: false }): Promise<void>;
}

interface UxpLocalFileSystem {
  getFileForOpening(options: { types: string[] }): Promise<UxpFile | null | undefined>;
  getFolder(): Promise<UxpFolder | null | undefined>;
}

interface UxpModule {
  storage: {
    localFileSystem: UxpLocalFileSystem;
    formats: { binary: symbol };
  };
}

const markers = require("./markers.js") as typeof import("./markers");
const applyMod = require("./apply.js") as typeof import("./apply");
const library = require("./linked-library.js") as typeof import("./linked-library");
const premiere = require("premierepro") as import("./host-types").PremiereHost;
const uxp = require("uxp") as UxpModule;

const MAX_BYTES = 16 * 1024 * 1024;

function outputName(sequence: string): string {
  const title = sequence.replace(/[^\p{L}\p{N} _-]/gu, " ").replace(/\s+/gu, " ").trim();
  return `${title.slice(0, 80).trim() || "Premiere sequence"} - ${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}.mp4`;
}

function setStatus(status: HTMLElement, message: string): void {
  status.textContent = message;
}

async function importMarkers(btn: HTMLButtonElement, status: HTMLElement): Promise<void> {
  btn.disabled = true;
  setStatus(status, "Choose a markers JSON file…");

  try {
    const file = await uxp.storage.localFileSystem.getFileForOpening({ types: ["json"] });
    if (!file) {
      setStatus(status, "Import cancelled.");
      return;
    }

    const { size } = await file.getMetadata();
    if (size > MAX_BYTES) {
      setStatus(status, "File is larger than 16 MB; please pick a smaller markers file.");
      return;
    }

    const text = await file.read();
    const plan: ReturnType<typeof markers.parseReviewMarkers> =
      markers.parseReviewMarkers(text);

    const { added, skipped } = await applyMod.applyReviewMarkers(premiere, plan);
    setStatus(
      status,
      `Imported ${added} marker${added === 1 ? "" : "s"}; skipped ${skipped}.`,
    );
  } catch (err) {
    const reason = err instanceof Error ? err.message : String(err);
    setStatus(status, "Import failed: " + reason);
  } finally {
    btn.disabled = false;
  }
}

async function exportSequence(btn: HTMLButtonElement, status: HTMLElement): Promise<void> {
  btn.disabled = true;
  try {
    const project = await premiere.Project.getActiveProject();
    const sequence = await project?.getActiveSequence();
    if (!sequence) throw new Error("Open a sequence in Premiere first.");
    setStatus(status, "Choose an MP4 export preset (.epr)…");
    const storage = uxp.storage.localFileSystem;
    const preset = await storage.getFileForOpening({ types: ["epr"] });
    if (!preset) {
      setStatus(status, "Export cancelled.");
      return;
    }
    const extension = await premiere.EncoderManager.getExportFileExtension(sequence, preset.nativePath);
    if (!/^\.?mp4$/i.test(extension)) throw new Error("Choose an Adobe preset that produces MP4.");
    setStatus(status, "Choose your CuePorch editor export folder…");
    const folder = await storage.getFolder();
    if (!folder) {
      setStatus(status, "Export cancelled.");
      return;
    }

    const name = outputName(sequence.name);
    const stagedName = "." + name;
    const separator = folder.nativePath.includes("\\") ? "\\" : "/";
    const target = folder.nativePath.replace(/[\\/]$/, "") + separator + stagedName;
    setStatus(status, "Rendering the full sequence in Premiere…");
    const exported = await premiere.EncoderManager.getManager().exportSequence(
      sequence, premiere.Constants.ExportType.IMMEDIATELY, target, preset.nativePath, true,
    );
    if (!exported) throw new Error("Premiere did not complete the export.");
    const rendered = await folder.getEntry(stagedName);
    if (!rendered.isFile || !(await rendered.getMetadata()).size) {
      throw new Error("Premiere did not produce the MP4.");
    }
    await folder.renameEntry(rendered, name, { overwrite: false });
    setStatus(status, `Saved ${name} for CuePorch. Check Editor exports for the import result.`);
  } catch (err) {
    const reason = err instanceof Error ? err.message : String(err);
    setStatus(status, "Export failed: " + reason);
  } finally {
    btn.disabled = false;
  }
}

function bind(): void {
  if (document.getElementById("linkWorkspace")) {
    library.bindLinkedLibrary(premiere, uxp.storage, outputName);
  }
  const btn = document.getElementById("importMarkers") as HTMLButtonElement | null;
  const status = document.getElementById("markerStatus") as HTMLElement | null;
  if (btn && status) {
    btn.addEventListener("click", () => {
      void importMarkers(btn, status);
    });
  }
  const exportButton = document.getElementById("exportSequence") as HTMLButtonElement | null;
  const exportStatus = document.getElementById("exportStatus");
  if (exportButton && exportStatus) {
    exportButton.addEventListener("click", () => {
      void exportSequence(exportButton, exportStatus);
    });
  }
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", bind);
} else {
  bind();
}
