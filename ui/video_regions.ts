import {checked, sessionMarker} from "./team_api.js";

interface RegionConfig {
  mode: "anywhere" | "allow" | "deny";
  areas: string[];
}

interface RegionsState {
  current: RegionConfig;
  pending: RegionConfig | null;
  waiting?: string;
}

const root = document.querySelector<HTMLElement>("main")!;
const access = document.querySelector<HTMLFormElement>("#regionsAccess")!;
const key = access.querySelector<HTMLInputElement>("input")!;
const team = root.dataset.teamAccess === "yes";
const work = root.dataset.work!;
const status = document.querySelector<HTMLElement>("#regionsStatus")!;
const panel = document.querySelector<HTMLElement>("#regionsPanel")!;
const activeSummary = document.querySelector<HTMLElement>("#activeSummary")!;
const pendingSummary = document.querySelector<HTMLElement>("#pendingSummary")!;
const form = document.querySelector<HTMLFormElement>("#regionsForm")!;
const areas = document.querySelector<HTMLTextAreaElement>("#regionsAreas")!;
const importInput = document.querySelector<HTMLInputElement>("#regionsImport")!;
const previewStatus = document.querySelector<HTMLElement>("#previewStatus")!;
const previewResult = document.querySelector<HTMLElement>("#previewResult")!;
const previewDetails = document.querySelector<HTMLElement>("#previewDetails")!;
const exportButton = document.querySelector<HTMLButtonElement>("#exportRegions")!;

type RegionMode = RegionConfig["mode"];

function regionPath(suffix = ""): string {
  return `/api/library/work/${work}/regions${suffix}`;
}

async function call(path: string, method = "GET", body?: object): Promise<Response> {
  return checked(await fetch(path, {
    method,
    headers: {
      Authorization: `Bearer ${key.value}`,
      ...(body ? {"Content-Type": "application/json"} : {}),
      ...(team ? {"X-CuePorch-Team": "1"} : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  }));
}

function describe(config: RegionConfig): string {
  if (config.mode === "anywhere") return "Anywhere";
  const label = config.mode === "allow" ? "Allow only" : "Deny";
  const list = config.areas.length ? config.areas.join(", ") : "(no locations listed)";
  return `${label}: ${list}`;
}

function renderState(state: RegionsState): void {
  activeSummary.textContent = describe(state.current);
  if (state.pending) {
    pendingSummary.textContent = `Pending ${describe(state.pending)}` +
      (state.waiting ? ` — ${state.waiting}` : "");
  } else {
    pendingSummary.textContent = "No pending change.";
  }
}

function selectedMode(): RegionMode | undefined {
  const radio = form.querySelector<HTMLInputElement>('input[name="mode"]:checked');
  return radio?.value as RegionMode | undefined;
}

function setMode(mode: RegionMode): void {
  form.querySelectorAll<HTMLInputElement>('input[name="mode"]').forEach((radio) => {
    radio.checked = radio.value === mode;
  });
}

function syncAreasState(): void {
  areas.disabled = selectedMode() === "anywhere";
}

function applyConfig(config: RegionConfig): void {
  setMode(config.mode);
  areas.value = config.areas.join("\n");
  syncAreasState();
}

async function refresh(): Promise<void> {
  try {
    const state: RegionsState = await (await call(regionPath())).json();
    panel.hidden = false;
    access.hidden = true;
    renderState(state);
    applyConfig(state.current);
    status.textContent = "";
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : "Unable to load regional availability.";
  }
}

async function previewFiles(): Promise<void> {
  const files = Array.from(importInput.files ?? []);
  if (files.length === 0) return;
  if (files.length > 2) {
    previewStatus.textContent = "Choose one or two CSV files.";
    return;
  }
  previewStatus.textContent = "Reading preview…";
  previewResult.hidden = true;
  try {
    const contents = await Promise.all(files.map((file) => file.text()));
    const config: RegionConfig =
      await (await call(regionPath("/import"), "POST", {files: contents})).json();
    applyConfig(config);
    previewResult.hidden = false;
    previewDetails.textContent = describe(config);
    previewStatus.textContent = "Preview loaded. Review the form and click Save to apply.";
  } catch (error) {
    previewStatus.textContent = error instanceof Error ? error.message : "Failed to preview CSVs.";
  }
}

async function save(): Promise<void> {
  const mode = selectedMode();
  if (!mode) {
    status.textContent = "Choose a mode.";
    return;
  }
  const list = areas.value.split("\n").map((line) => line.trim()).filter((line) => line.length > 0);
  if (mode !== "anywhere" && list.length === 0) {
    status.textContent = "Enter at least one location.";
    return;
  }
  status.textContent = "Saving…";
  try {
    const state: RegionsState =
      await (await call(regionPath(), "PUT", {mode, areas: list})).json();
    renderState(state);
    status.textContent = state.pending ? "Pending change queued." : "Saved.";
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : "Unable to save.";
  }
}

async function exportCsv(): Promise<void> {
  status.textContent = "Preparing CSV download…";
  try {
    const response = await call(regionPath("/export"));
    const blob = await response.blob();
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `regions-${work}.csv`;
    document.body.append(anchor);
    anchor.click();
    anchor.remove();
    URL.revokeObjectURL(url);
    status.textContent = "Downloaded active CSV.";
  } catch (error) {
    status.textContent = error instanceof Error ? error.message : "Unable to download CSV.";
  }
}

access.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!key.value) return;
  if (!team) sessionStorage.setItem("cueporchOperator", key.value);
  void refresh();
});

form.addEventListener("submit", (event) => {
  event.preventDefault();
  void save();
});

form.addEventListener("change", (event) => {
  if ((event.target as HTMLElement).matches('input[name="mode"]')) {
    syncAreasState();
  }
});

importInput.addEventListener("change", () => {
  void previewFiles();
});

exportButton.addEventListener("click", () => {
  void exportCsv();
});

key.value = team ? sessionMarker : sessionStorage.getItem("cueporchOperator") || "";
if (team) access.hidden = true;
if (key.value) void refresh();
