type LiveMetrics = Record<"live" | "replay", {loads: number; plays: number; watched_ms: number}>;
interface Workspace {name: string; state: string; metrics: LiveMetrics | null}
interface Period {from: string; to: string}
interface EventReport extends Period {events: {title: string; metrics: LiveMetrics}[]}
interface OccurrenceReport extends Period {
  occurrences: {id: string; title: string; opens: number; starts: string; state: string; metrics: LiveMetrics}[];
}
interface OrganizationReport extends Period {complete: boolean; totals: LiveMetrics; workspaces: Workspace[]}

const states: Record<string, string> = {
  ready: "Included", complete: "Complete", partial: "Partial", unavailable: "Unavailable",
  grant_refused: "Grant expired or refused", origin_disabled: "Origin disabled", enrollment_changed: "Enrollment changed",
  measured: "Measured",
};

export function setupTeamLiveAnalytics(call: (path: string) => Promise<Response>) {
  const panel = document.querySelector<HTMLElement>("#teamLiveAnalytics")!;
  const form = panel.querySelector<HTMLFormElement>("#teamLiveAnalyticsFilter")!;
  const status = panel.querySelector<HTMLElement>("#teamLiveAnalyticsStatus")!;
  const result = panel.querySelector<HTMLElement>("#teamLiveAnalyticsResults")!;
  const heading = panel.querySelector<HTMLTableCellElement>("#teamLiveAnalyticsGroup")!;
  const occurrenceHeading = panel.querySelector<HTMLTableCellElement>("#teamLiveAnalyticsOccurrence")!;
  const rows = panel.querySelector<HTMLTableSectionElement>("#teamLiveAnalyticsRows")!;
  const scope = form.elements.namedItem("scope") as HTMLSelectElement;
  const from = form.elements.namedItem("from") as HTMLInputElement;
  const to = form.elements.namedItem("to") as HTMLInputElement;
  const download = form.querySelector<HTMLButtonElement>("#teamLiveAnalyticsExport")!;
  const number = new Intl.NumberFormat(undefined, {maximumFractionDigits: 3});
  let loaded: {path: string; filename: string} | undefined;
  let request = 0;

  function clear() {
    request++;
    loaded = undefined;
    download.disabled = true;
    result.hidden = true;
    status.textContent = "";
    rows.replaceChildren();
  }

  function addRows(name: string, metrics: LiveMetrics | null, state: string, occurrence = "") {
    for (const phase of ["live", "replay"] as const) {
      const value = metrics?.[phase];
      const row = rows.insertRow();
      const numbers = value ? [value.loads, value.plays, value.watched_ms / 1000].map(item => number.format(item)) : ["—", "—", "—"];
      const cells = [name];
      if (!occurrenceHeading.hidden) cells.push(occurrence || "—");
      cells.push(phase === "live" ? "Live" : "Replay", states[state] || state, ...numbers);
      for (const cell of cells) row.insertCell().textContent = cell;
    }
  }

  function occurrenceLabel(starts: string) {
    return starts.replace("T", " ").replace("+00:00", " UTC");
  }

  function path(mode: string, period: Period) {
    const query = new URLSearchParams();
    if (period.from) query.set("from", period.from);
    if (period.to) query.set("to", period.to);
    return `analytics/${mode}?${query}`;
  }

  async function load() {
    clear();
    const ticket = request;
    const mode = scope.value;
    status.textContent = "Loading live analytics…";
    try {
      const data: EventReport | OccurrenceReport | OrganizationReport = await (await call(path(mode, {from: from.value, to: to.value}))).json();
      if (ticket !== request) return;
      from.value = data.from;
      to.value = data.to;
      occurrenceHeading.hidden = !("occurrences" in data);
      if ("events" in data) {
        heading.textContent = "Event";
        for (const item of data.events) addRows(item.title, item.metrics, "");
        status.textContent = data.events.length ? "" : "No measured event activity in this date range.";
      } else if ("occurrences" in data) {
        heading.textContent = "Event";
        for (const item of data.occurrences) {
          addRows(item.title, item.metrics, item.state, occurrenceLabel(item.starts));
        }
        status.textContent = data.occurrences.length
          ? "Only occurrences with measured playback are listed. Missing playback data is not reported as zero."
          : "No measured occurrence activity in this date range. Missing playback data is not reported as zero.";
      } else {
        heading.textContent = "Workspace";
        addRows("Organization", data.totals, data.complete ? "complete" : "partial");
        for (const item of data.workspaces) addRows(item.name, item.metrics, item.state);
        status.textContent = data.complete ? "All enrolled workspaces included." : "Partial report. Review each workspace’s status.";
      }
      loaded = {path: path(mode, data), filename: mode === "events" ? "team-live-events.csv"
        : mode === "occurrences" ? "team-live-occurrences.csv" : "organization-live-analytics.csv"};
      download.disabled = false;
      result.hidden = !rows.rows.length;
    } catch (error) {
      if (ticket === request) status.textContent = (error as Error).message;
    }
  }

  form.oninput = clear;
  form.onsubmit = event => { event.preventDefault(); void load(); };
  download.onclick = async () => {
    const selection = loaded;
    if (!selection) return;
    try {
      const file = URL.createObjectURL(await (await call(selection.path + "&format=csv")).blob());
      if (loaded === selection) {
        const link = document.createElement("a");
        link.href = file;
        link.download = selection.filename;
        link.click();
      }
      setTimeout(() => URL.revokeObjectURL(file), 1000);
    } catch (error) {
      if (loaded === selection) status.textContent = (error as Error).message;
    }
  };

  return () => { panel.hidden = false; };
}
