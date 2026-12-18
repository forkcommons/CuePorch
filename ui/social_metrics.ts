type Metric = "views" | "impressions" | "likes" | "comments" | "shares";
interface Publication { id: string; work: string; title: string; provider: string; link: string | null }
interface Counts { status: string; metrics: Record<Metric, number | null>; reason?: string | null }
interface Report { publications: Publication[]; next: string | null }
interface Summary {
  count: number;
  statuses: Record<string, number>;
  totals: Record<Metric, number | null>;
  reported: Record<Metric, number>;
}
interface VideoSummary extends Summary { work: string; title: string }
interface DestinationSummary extends Summary { provider: string; provider_name: string; destination: string | null }
interface ConsolidatedReport extends Summary {
  filters: { video: string | null; provider: string | null; destination: string | null };
  publications: Array<{
    id: string; work: string; title: string; provider: string; provider_name: string;
    destination: string | null; link: string | null; status: string; reason: string | null;
    metrics: Record<Metric, number | null>;
  }>;
  videos: VideoSummary[];
  destinations: DestinationSummary[];
  truncated: boolean;
}

interface CsvReport {
  blob: Blob;
  truncated: boolean;
  limit: number | null;
}

const metrics: Metric[] = ["views", "impressions", "likes", "comments", "shares"];
const team = document.body.dataset.team === "1";
const work = document.body.dataset.work || null;
const identity = document.querySelector<HTMLFormElement>("#socialMetricsIdentity");
const key = identity?.querySelector("input");
const panel = document.querySelector<HTMLElement>("#socialMetricsPanel")!;
const status = document.querySelector<HTMLElement>("#socialMetricsStatus")!;
const provider = document.querySelector<HTMLSelectElement>("#socialMetricsProvider")!;
const rows = document.querySelector<HTMLTableSectionElement>("#socialMetricsRows")!;
const totals = document.querySelector<HTMLTableSectionElement>("#socialMetricsTotals")!;
const more = document.querySelector<HTMLButtonElement>("#socialMetricsMore")!;
const reportButton = document.querySelector<HTMLButtonElement>("#socialMetricsReport")!;
const csvButton = document.querySelector<HTMLButtonElement>("#socialMetricsCsv")!;
const reportPanel = document.querySelector<HTMLElement>("#socialMetricsReportPanel")!;
const reportSummary = document.querySelector<HTMLElement>("#socialMetricsReportSummary")!;
const reportRows = document.querySelector<HTMLTableSectionElement>("#socialMetricsReportRows")!;
const number = new Intl.NumberFormat();
const results = new Map<string, Counts>();
const providerNames = new Map(Array.from(provider.options, option => [option.value, option.text]));
const providerChoice = new URL(location.href).searchParams.get("provider") || "";
const messages: Record<string, string> = {
  reported: "Provider reported",
  unavailable: "Unavailable from provider",
  permission: "Check the provider grant and app permissions",
  disconnected: "Connect this provider account",
  rate_limit: "Provider rate limit reached. Try later.",
};
let cursor: string | null = null;
let generation = 0;
let reportGeneration = 0;
let filterGeneration = 0;
let publications: Publication[] = [];
if (providerNames.has(providerChoice)) provider.value = providerChoice;
if (key) key.value = sessionStorage.getItem("cueporchOperator") || "";

async function request(suffix: string, body?: { video: string | null }) {
  const headers: Record<string, string> = {
    Authorization: "Bearer " + (team ? "team-session" : key?.value || ""),
  };
  if (body) {
    headers["Content-Type"] = "application/json";
    headers["X-CuePorch-Social-Metrics"] = "1";
    if (team) headers["X-CuePorch-Team"] = "1";
  }
  const response = await fetch("/api/analytics/social" + suffix, {
    headers, method: body ? "POST" : "GET", body: body ? JSON.stringify(body) : undefined,
  });
  if (!response.ok) throw new Error("Social analytics is unavailable for this account or video.");
  return response.json();
}

async function reportRequest(format: "csv"): Promise<CsvReport>;
async function reportRequest(format: "json"): Promise<ConsolidatedReport>;
async function reportRequest(format: "json" | "csv"): Promise<ConsolidatedReport | CsvReport> {
  const headers: Record<string, string> = {
    Authorization: "Bearer " + (team ? "team-session" : key?.value || ""),
  };
  const query = new URLSearchParams();
  if (work) query.set("video", work);
  if (provider.value) query.set("provider", provider.value);
  query.set("format", format);
  const response = await fetch("/api/analytics/social/report?" + query, { headers });
  if (!response.ok) throw new Error("Social analytics report is unavailable for this account or video.");
  if (format === "csv") {
    const rawLimit = Number(response.headers.get("X-CuePorch-Report-Limit"));
    return {
      blob: await response.blob(),
      truncated: response.headers.get("X-CuePorch-Report-Truncated") === "true",
      limit: Number.isInteger(rawLimit) && rawLimit > 0 ? rawLimit : null,
    };
  }
  return response.json();
}

function renderTotals() {
  totals.replaceChildren();
  totals.hidden = !provider.value || !results.size;
  if (totals.hidden) return;
  const row = totals.insertRow();
  row.insertCell().textContent = "Total for refreshed posts";
  row.insertCell().textContent = providerNames.get(provider.value) || "";
  const current = new Map(publications.flatMap(post => {
    const outcome = results.get(post.id);
    return outcome ? [[post.link || post.id, outcome] as const] : [];
  }));
  for (const name of metrics) {
    const known = [...current.values()].flatMap(result => result.metrics[name] ?? []);
    const total = known.reduce((sum, value) => sum + BigInt(value), 0n);
    row.insertCell().textContent = known.length ? number.format(total) + ` (${known.length} reported)` : "Unavailable";
  }
  row.insertCell();
}

function renderReportRow(group: string, name: string, summary: Summary) {
  const row = reportRows.insertRow();
  row.insertCell().textContent = group;
  row.insertCell().textContent = name;
  row.insertCell().textContent = String(summary.count);
  row.insertCell().textContent = String(summary.statuses.reported ?? 0);
  row.insertCell().textContent = String(summary.statuses.unavailable ?? 0);
  for (const metric of metrics) {
    const total = summary.totals[metric];
    const count = summary.reported[metric] ?? 0;
    row.insertCell().textContent = total === null ? "Unavailable" : number.format(total) + ` (${count} reported)`;
  }
}

function renderReport(report: ConsolidatedReport) {
  reportRows.replaceChildren();
  renderReportRow("Overall", "All publications", report);
  for (const video of report.videos) renderReportRow("Video", video.title, video);
  for (const destination of report.destinations) {
    const name = destination.provider_name + (destination.destination ? ` · ${destination.destination}` : "");
    renderReportRow("Destination", name, destination);
  }
  const counts = Object.entries(report.statuses).map(([name, count]) => `${count} ${name}`).join(", ");
  reportSummary.textContent = `${report.count} publication${report.count === 1 ? "" : "s"}`
    + (counts ? ` · ${counts}` : "") + (report.truncated ? " · truncated" : "");
  reportPanel.hidden = false;
}

function renderPublication(publication: Publication) {
  const row = rows.insertRow();
  const link = document.createElement("a");
  const params = new URLSearchParams({video: publication.work, provider: publication.provider});
  if (team) params.set("team", "1");
  link.href = "/operator/analytics/social?" + params;
  link.textContent = publication.title;
  row.insertCell().append(link);
  const platform = providerNames.get(publication.provider) || publication.provider;
  const providerCell = row.insertCell();
  if (publication.link) {
    const published = document.createElement("a");
    published.href = publication.link;
    published.rel = "noreferrer";
    published.textContent = platform;
    providerCell.append(published);
  } else {
    providerCell.textContent = platform;
  }
  const cells = metrics.map(() => row.insertCell());
  const controls = row.insertCell();
  const state = document.createElement("span");
  state.setAttribute("role", "status");
  const refresh = document.createElement("button");
  refresh.type = "button";
  refresh.textContent = "Refresh metrics";
  refresh.setAttribute("aria-label", `Refresh metrics for ${publication.title} on ${providerNames.get(publication.provider)}`);
  controls.append(refresh, " ", state);
  for (const cell of cells) cell.textContent = "Pending";
  refresh.onclick = async () => {
    const requestGeneration = generation;
    refresh.disabled = true;
    state.textContent = "Reading provider...";
    results.delete(publication.id);
    for (const cell of cells) cell.textContent = "Pending";
    renderTotals();
    try {
      const result: Counts = await request("/" + encodeURIComponent(publication.id), {video: work});
      if (generation !== requestGeneration) return;
      results.set(publication.id, result);
      for (const [index, name] of metrics.entries()) {
        const value = result.metrics[name];
        cells[index].textContent = value === null ? "Unavailable" : number.format(value);
      }
      state.textContent = messages[result.status] || messages.unavailable;
      if (result.reason) state.title = result.reason;
      renderTotals();
    } catch {
      for (const cell of cells) cell.textContent = "Unavailable";
      state.textContent = messages.unavailable;
    } finally {
      refresh.disabled = false;
    }
  };
}

async function load(append = false) {
  const requestGeneration = ++generation;
  if (!append) {
    filterGeneration++;
    reportGeneration++;
    reportButton.disabled = false;
    cursor = null;
    rows.replaceChildren();
    results.clear();
    publications = [];
    reportPanel.hidden = true;
    reportRows.replaceChildren();
    reportSummary.textContent = "";
    renderTotals();
  }
  status.textContent = "Loading publications...";
  more.disabled = true;
  const query = new URLSearchParams();
  if (work) query.set("video", work);
  if (provider.value) query.set("provider", provider.value);
  if (cursor) query.set("before", cursor);
  try {
    const report: Report = await request("?" + query);
    if (generation !== requestGeneration) return;
    publications.push(...report.publications);
    report.publications.forEach(renderPublication);
    cursor = report.next;
    more.hidden = !cursor;
    panel.hidden = false;
    if (identity) identity.hidden = true;
    status.textContent = publications.length ? "" : "No eligible confirmed publications.";
  } catch (error) {
    if (generation !== requestGeneration) return;
    status.textContent = (error as Error).message;
    panel.hidden = true;
    if (identity) identity.hidden = false;
  } finally {
    more.disabled = false;
  }
}

if (identity) identity.onsubmit = event => { event.preventDefault(); void load(); };
provider.onchange = () => void load();
more.onclick = () => void load(true);
reportButton.onclick = async () => {
  const requestGeneration = ++reportGeneration;
  reportButton.disabled = true;
  status.textContent = "Loading social report...";
  try {
    const report = await reportRequest("json");
    if (requestGeneration !== reportGeneration) return;
    renderReport(report);
    status.textContent = "";
  } catch (error) {
    if (requestGeneration !== reportGeneration) return;
    reportPanel.hidden = true;
    status.textContent = (error as Error).message;
  } finally {
    if (requestGeneration === reportGeneration) reportButton.disabled = false;
  }
};
csvButton.onclick = async () => {
  const requestGeneration = filterGeneration;
  csvButton.disabled = true;
  try {
    const { blob, truncated, limit } = await reportRequest("csv");
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = "cueporch-social-report.csv";
    document.body.append(link);
    link.click();
    link.remove();
    URL.revokeObjectURL(url);
    if (requestGeneration !== filterGeneration) return;
    if (truncated) {
      status.textContent = limit
        ? `CSV report downloaded, truncated to the newest ${limit} publications.`
        : "CSV report downloaded, truncated to the newest publications.";
    } else if (status.textContent.startsWith("CSV report downloaded")) {
      status.textContent = "";
    }
  } catch (error) {
    if (requestGeneration !== filterGeneration) return;
    status.textContent = (error as Error).message;
  } finally {
    csvButton.disabled = false;
  }
};
if (team || key?.value) void load();
