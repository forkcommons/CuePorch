type Request = <T>(path: string, method?: string, body?: object) => Promise<T>;
type Scope = "live" | "replay";
interface Metrics { loads: number; plays: number; watched_ms: number; }
type Totals = Record<Scope, Metrics>;
interface Enrollment { id: string; name: string; origin: string; revision: string; }
interface Workspace { name: string; state: string; metrics: Totals | null; }
interface Report { complete: boolean; totals: Totals; workspaces: Workspace[]; }

export function setupOrganizationLiveAnalytics(request: Request, download: (path: string, filename: string) => Promise<void>) {
  const path = "/api/operator/live-api/reporting-workspaces";
  const panel = document.querySelector<HTMLDetailsElement>("#organizationLiveAnalytics")!;
  const roster = panel.querySelector<HTMLUListElement>("ul")!;
  const enrollment = panel.querySelector<HTMLFormElement>("#organizationEnrollment")!;
  const report = panel.querySelector<HTMLFormElement>("#organizationReportDates")!;
  const rows = panel.querySelector<HTMLTableSectionElement>("tbody")!;
  const status = panel.querySelector<HTMLElement>("[role=status]")!;
  const downloadCsv = panel.querySelector<HTMLButtonElement>("#organizationReportCsv")!;
  const cancel = panel.querySelector<HTMLButtonElement>("#cancelOrganizationEnrollment")!;
  const name = enrollment.elements.namedItem("name") as HTMLInputElement;
  const origin = enrollment.elements.namedItem("origin") as HTMLInputElement;
  const token = enrollment.elements.namedItem("token") as HTMLInputElement;
  let editing: Enrollment | undefined;
  let pending = false;

  async function perform(action: () => Promise<void>, message = "") {
    if (pending) return;
    pending = true;
    panel.inert = true;
    status.textContent = "";
    try {
      await action();
      if (message) status.textContent = message;
    } catch (error) {
      status.textContent = error instanceof Error ? error.message : "The report could not be loaded.";
    } finally {
      panel.inert = false;
      pending = false;
    }
  }

  function edit(entry?: Enrollment) {
    editing = entry;
    name.value = entry?.name || "";
    origin.value = entry?.origin || "";
    origin.readOnly = Boolean(entry);
    token.value = "";
    cancel.hidden = !entry;
  }

  function button(text: string, click: () => void) {
    const control = document.createElement("button");
    control.type = "button";
    control.textContent = text;
    control.onclick = click;
    return control;
  }

  async function readRoster() {
    const entries = (await request<{workspaces: Enrollment[]}>(path)).workspaces;
    roster.replaceChildren(...entries.map(entry => {
      const row = document.createElement("li");
      const replace = button("Replace grant for " + entry.name, () => { edit(entry); token.focus(); });
      const remove = button("Remove " + entry.name, () => void perform(async () => {
        await request(path + "/" + entry.id, "DELETE", {revision: entry.revision});
        edit();
        rows.replaceChildren();
        await readRoster();
      }, "Workspace removed from reporting."));
      row.append(entry.name + " · " + entry.origin + " ", replace, " ", remove);
      return row;
    }));
    enrollment.hidden = report.hidden = false;
  }

  function reportUrl(csv = false) {
    const params = new URLSearchParams();
    for (const key of ["from", "to"]) {
      const value = String(new FormData(report).get(key) || "");
      if (value) params.set(key, value);
    }
    if (csv) params.set("format", "csv");
    return path + "/report?" + params.toString();
  }

  function addRows(workspace: Workspace) {
    const states: Record<string, string> = {
      ready: "Included", unavailable: "Unavailable", grant_refused: "Grant expired or refused",
      origin_disabled: "Origin disabled", enrollment_changed: "Enrollment changed",
    };
    for (const phase of ["live", "replay"] as const) {
      const totals = workspace.metrics?.[phase];
      const row = rows.insertRow();
      for (const value of [workspace.name, phase, states[workspace.state] || workspace.state,
        totals?.loads, totals?.plays, totals ? totals.watched_ms / 1000 : undefined]) {
        row.insertCell().textContent = value === undefined ? "—" : String(value);
      }
    }
  }

  panel.ontoggle = () => {
    if (panel.open) void perform(readRoster);
    else token.value = "";
  };
  enrollment.onsubmit = event => {
    event.preventDefault();
    void perform(async () => {
      const payload = {name: name.value, origin: origin.value, token: token.value, revision: editing?.revision};
      token.value = "";
      await request(editing ? path + "/" + editing.id : path, editing ? "PUT" : "POST", payload);
      edit();
      rows.replaceChildren();
      await readRoster();
    }, "Workspace reporting grant saved.");
  };
  cancel.onclick = () => edit();
  report.onsubmit = event => {
    event.preventDefault();
    void perform(async () => {
      const result = await request<Report>(reportUrl());
      rows.replaceChildren();
      addRows({name: "Organization", state: result.complete ? "Complete" : "Partial", metrics: result.totals});
      result.workspaces.forEach(addRows);
      status.textContent = result.complete ? "All enrolled workspaces included." : "Partial report. Review each workspace’s status.";
    });
  };
  downloadCsv.onclick = () => void perform(() => download(reportUrl(true), "cueporch-organization-live-analytics.csv"));
}
