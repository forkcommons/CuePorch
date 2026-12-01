type Metric = "views" | "impressions" | "likes" | "comments" | "shares";
interface Publication { id: string; work: string; title: string; provider: string; link: string | null }
interface Counts { status: string; metrics: Record<Metric, number | null> }
interface Report { publications: Publication[]; next: string | null }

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
    cursor = null;
    rows.replaceChildren();
    results.clear();
    publications = [];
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
if (team || key?.value) void load();
