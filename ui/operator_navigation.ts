import {sessionMarker, teamRequest, type Member, type WorkspaceLink} from "./team_api.js";

interface UsageTotals {
  jobs: number;
  succeeded: number;
  failed: number;
  in_progress: number;
  audio_seconds: number;
  tokens: number;
  duration_seconds: number;
}

interface UsageBackend extends UsageTotals {
  backend?: string;
  backend_kind?: string;
  provider?: string;
  model?: string;
  label: string;
}

interface UsageFeature extends UsageTotals {
  feature: string;
  label: string;
  backends: UsageBackend[];
}

interface UsageLimit {
  limit: number | null;
  used: number;
  remaining: number | null;
  percent: number | null;
  status: string;
}

interface UsageReport {
  range: {key: string; since: string; until: string};
  totals: UsageTotals;
  features: UsageFeature[];
  backends: UsageBackend[];
  soft_limits: {status: string; items: Record<string, UsageLimit>; warnings: string[]};
  warnings: string[];
}

const usageLimitLabels: Record<string, string> = {
  jobs: "30-day jobs",
  audio_seconds: "30-day audio seconds",
  tokens: "30-day tokens",
};

function formatUsageValue(value: number, digits = 0) {
  return Number.isFinite(value) ? value.toLocaleString(undefined, {maximumFractionDigits: digits}) : "0";
}

function formatUsageTime(seconds: number) {
  if (!seconds) return "0s";
  if (seconds < 60) return `${formatUsageValue(seconds, 1)}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${Math.round(seconds % 60)}s`;
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}

function usageSummaryText(totals: UsageTotals) {
  const parts = [`${totals.jobs} AI jobs`, `${totals.succeeded} succeeded`, `${totals.failed} not completed`];
  if (totals.in_progress) parts.push(`${totals.in_progress} in progress`);
  parts.push(`${formatUsageValue(totals.audio_seconds, 1)}s audio`, `${formatUsageValue(totals.tokens)} tokens`,
    `${formatUsageTime(totals.duration_seconds)} processing`);
  return parts.join(" · ");
}

function usageBreakdownText(row: UsageTotals) {
  return `${row.jobs} jobs (${row.succeeded} succeeded, ${row.failed} failed) · `
    + `${formatUsageValue(row.audio_seconds, 1)}s audio · ${formatUsageValue(row.tokens)} tokens`;
}

function usageListItem(text: string) {
  const item = document.createElement("li");
  item.textContent = text;
  return item;
}

function showUsageWarnings(element: HTMLElement, warnings: string[]) {
  element.textContent = warnings.join(" ");
  element.hidden = warnings.length === 0;
}

function usageLimitsText(items: Record<string, UsageLimit>) {
  const configured = Object.entries(items).filter(([, item]) => item.limit !== null);
  if (!configured.length) return "No soft usage caps configured.";
  return configured.map(([key, item]) =>
    `${usageLimitLabels[key] || key}: ${formatUsageValue(item.used, 2)} of ${formatUsageValue(item.limit ?? 0, 2)} used `
    + `(${item.status}${item.percent === null ? "" : `, ${item.percent}%`})`).join(" · ");
}

let loadOperatorAiUsage: (() => Promise<void>) | null = null;

export function refreshOperatorAiUsage() {
  return loadOperatorAiUsage?.() ?? Promise.resolve();
}

const navigation = document.querySelector<HTMLDetailsElement>(".operator-navigation");
if (navigation) {
  for (const toggle of navigation.querySelectorAll<HTMLButtonElement>("[data-studio-nav-more-toggle]")) {
    const panelId = toggle.getAttribute("aria-controls");
    const panel = panelId ? document.getElementById(panelId) : null;
    if (!panel) continue;
    const setExpanded = (expanded: boolean) => {
      toggle.setAttribute("aria-expanded", String(expanded));
      panel.hidden = !expanded;
    };
    if (panel.querySelector("a[aria-current]")) setExpanded(true);
    toggle.addEventListener("click", () => {
      setExpanded(toggle.getAttribute("aria-expanded") !== "true");
    });
  }
  try {
    const preference = "cueporchWorkspaceNavigation";
    navigation.open = localStorage.getItem(preference) !== "collapsed";
    const savePreference = () => localStorage.setItem(preference, navigation.open ? "expanded" : "collapsed");
    navigation.addEventListener("toggle", (event) => {
      if (event.target === navigation) savePreference();
    });
    // A navigation can unload the document before the queued toggle event fires.
    window.addEventListener("pagehide", savePreference);
  } catch {
    // The native disclosure still works when storage is blocked.
  }
}

export function showWorkspaceSwitcher(workspaces: WorkspaceLink[]) {
  const linked = navigation?.querySelector<HTMLElement>("#linkedWorkspaces");
  if (!linked) return;
  linked.querySelector("ul")!.replaceChildren(...workspaces.map(workspace => {
    const item = document.createElement("li");
    const link = document.createElement("a");
    link.href = new URL("/team", workspace.origin).href;
    link.rel = "noreferrer";
    link.textContent = workspace.name;
    item.append(link);
    return item;
  }));
  linked.hidden = workspaces.length === 0;
}

export function showTeamNavigation(member?: Member, operator = false, identity = false) {
  const owner = member?.role === "owner";
  const authenticated = Boolean(member || operator || identity);
  const access: Record<string, boolean> = {
    manager: operator || owner || member?.role === "admin",
    creator: Boolean(member && member.role !== "viewer"),
    owner: operator || owner,
    identity: identity || owner,
  };
  for (const link of document.querySelectorAll<HTMLAnchorElement>("[data-team-navigation] a[data-access]")) {
    link.hidden = !access[link.dataset.access!];
  }
  if (navigation?.querySelector("[data-team-navigation]")) {
    navigation.hidden = !authenticated;
    navigation.dataset.teamAuthenticated = authenticated ? "true" : "false";
    navigation.dataset.signedIn = member ? "true" : "false";
  }
  if (member?.workspaces || !member) showWorkspaceSwitcher(member?.workspaces ?? []);
}

export async function refreshTeamNavigation(force = false) {
  if (force || (navigation?.dataset.signedIn !== "false" && navigation?.dataset.teamAuthenticated !== "false")) {
    const result = await teamRequest("account");
    if (result.ok) {
      if (navigation) {
        navigation.dataset.signedIn = "true";
        navigation.dataset.teamAuthenticated = "true";
      }
      showTeamNavigation(await result.json() as Member);
      return;
    }
  }
  const credential = sessionStorage.getItem("cueporchOperator");
  if (credential && credential !== sessionMarker && (await teamRequest("settings", "GET", {}, credential)).ok) {
    showTeamNavigation(undefined, true);
    const response = await fetch("/api/team/identity", {
      method: "HEAD", headers: {Authorization: `Bearer ${credential}`},
    });
    if (response.ok) showTeamNavigation(undefined, true, true);
    return;
  }
  showTeamNavigation();
}

const team = navigation?.querySelector("[data-team-navigation]");
if (team && !team.closest("#teamLibrary")) void refreshTeamNavigation().catch(() => {});

const aiUsageCard = document.querySelector<HTMLDetailsElement>("#operatorAiUsage");
if (aiUsageCard) {
  const range = aiUsageCard.querySelector<HTMLSelectElement>("#operatorAiUsageRange")!;
  const refresh = aiUsageCard.querySelector<HTMLButtonElement>("#operatorAiUsageRefresh")!;
  const warnings = aiUsageCard.querySelector<HTMLElement>("#operatorAiUsageWarnings")!;
  const total = aiUsageCard.querySelector<HTMLElement>("#operatorAiUsageTotal")!;
  const limits = aiUsageCard.querySelector<HTMLElement>("#operatorAiUsageLimits")!;
  const features = aiUsageCard.querySelector<HTMLUListElement>("#operatorAiUsageFeatures")!;
  const backends = aiUsageCard.querySelector<HTMLUListElement>("#operatorAiUsageBackends")!;
  const csv = aiUsageCard.querySelector<HTMLAnchorElement>("#operatorAiUsageCsv")!;
  const status = aiUsageCard.querySelector<HTMLElement>("#operatorAiUsageStatus")!;

  const showReport = (report: UsageReport) => {
    aiUsageCard.hidden = false;
    total.textContent = usageSummaryText(report.totals);
    showUsageWarnings(warnings, report.warnings || report.soft_limits?.warnings || []);
    limits.textContent = usageLimitsText(report.soft_limits?.items || {});
    limits.hidden = false;
    features.replaceChildren(...(report.features.length ? report.features.map(feature => {
      const backendText = feature.backends?.length
        ? ` · ${feature.backends.map(backend => `${backend.label} (${backend.jobs})`).join(", ")}`
        : "";
      return usageListItem(`${feature.label}: ${usageBreakdownText(feature)}${backendText}`);
    }) : [usageListItem("No AI usage in this range.")]));
    features.hidden = false;
    backends.replaceChildren(...(report.backends.length ? report.backends.map(backend =>
      usageListItem(`${backend.label}: ${usageBreakdownText(backend)}`)) : [usageListItem("No AI usage in this range.")]));
    backends.hidden = false;
  };

  const load = async () => {
    const credential = sessionStorage.getItem("cueporchOperator") || "";
    if (!credential || credential === sessionMarker) {
      aiUsageCard.hidden = true;
      return;
    }
    status.textContent = "";
    try {
      const query = `range=${encodeURIComponent(range.value)}`;
      const response = await fetch(`/api/ai/usage?${query}`, {
        headers: {Authorization: `Bearer ${credential}`},
      });
      if (!response.ok) {
        aiUsageCard.hidden = true;
        return;
      }
      csv.href = `/api/ai/usage.csv?${query}`;
      if (navigation) navigation.hidden = false;
      showReport(await response.json() as UsageReport);
    } catch {
      aiUsageCard.hidden = true;
    }
  };

  range.onchange = () => void load();
  refresh.onclick = () => void load();
  csv.addEventListener("click", async event => {
    event.preventDefault();
    const credential = sessionStorage.getItem("cueporchOperator") || "";
    if (!credential || credential === sessionMarker) return;
    status.textContent = "";
    try {
      const response = await fetch(`/api/ai/usage.csv?range=${encodeURIComponent(range.value)}`, {
        headers: {Authorization: `Bearer ${credential}`},
      });
      if (!response.ok) throw new Error(`Export failed (${response.status}).`);
      const link = document.createElement("a");
      link.href = URL.createObjectURL(await response.blob());
      link.download = "cueporch-ai-usage-ledger.csv";
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(link.href), 1000);
    } catch (error) {
      status.textContent = error instanceof Error ? error.message : String(error);
    }
  });
  loadOperatorAiUsage = load;
  void load();
}
