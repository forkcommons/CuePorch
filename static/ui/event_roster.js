import { setupHubSpot } from "./event_hubspot.js";
import { setupMarketo } from "./event_marketo.js";
import { setupMailchimp } from "./event_mailchimp.js";
import { setupMarketoImport } from "./event_marketo_import.js";
import { setupSalesforceImport } from "./event_salesforce_import.js";
const sourceNames = { form: "Registration form", api: "API", csv: "CSV import", hubspot: "HubSpot", "hubspot-scheduled": "HubSpot automatic refresh",
    salesforce: "Salesforce",
    "salesforce-scheduled": "Salesforce automatic import",
    marketo: "Marketo",
    "marketo-scheduled": "Marketo automatic import",
    "retained-link": "Retained join link" };
function watchTime(seconds) {
    if (seconds === undefined)
        return "—";
    return seconds.toLocaleString(undefined, { maximumFractionDigits: 1 }) + " s";
}
const replayWatchedFormat = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });
function replayWatched(fraction) {
    return fraction == null ? "—" : replayWatchedFormat.format(fraction);
}
function registrations(count) {
    return `${count.toLocaleString()} ${count === 1 ? "registration" : "registrations"}`;
}
export function setupEventRoster(request, download) {
    const panel = document.querySelector("#eventRoster");
    const form = document.querySelector("#eventRosterSearch");
    const rows = document.querySelector("#eventRosterRows");
    const prev = document.querySelector("#eventRosterPrevious");
    const next = document.querySelector("#eventRosterNext");
    const exportCsv = document.querySelector("#eventRosterDownload");
    const exportAttendance = document.querySelector("#eventAttendanceDownload");
    const attendanceSummary = document.querySelector("#eventAttendanceSummary");
    const status = document.querySelector("#eventRosterStatus");
    let base = "";
    let occurrence = 0;
    let page = 0;
    let pageSize = 0;
    let generation = 0;
    let filter = "";
    async function load(offset) {
        if (!base)
            return;
        const ticket = ++generation;
        const query = new URLSearchParams({ email: filter, offset: String(offset) });
        status.textContent = "Loading attendees…";
        attendanceSummary.textContent = "";
        prev.disabled = next.disabled = true;
        rows.replaceChildren();
        try {
            const result = await request(base + "/registrants?" + query);
            if (ticket !== generation)
                return;
            page = result.offset;
            pageSize = result.page_size;
            const { registered, measured_live, unmeasured_live, confirmed_live, live_attendance_fraction, measured_live_attendance_fraction } = result.attendance;
            attendanceSummary.textContent = measured_live === 0
                ? `No consented live attendance measurements for ${registrations(registered)}. Live attendance is unknown.`
                : `${confirmed_live.toLocaleString()} of ${registrations(registered)} had confirmed live attendance (${replayWatched(live_attendance_fraction)} at minimum). ${measured_live.toLocaleString()} shared consented live watch data; ${unmeasured_live.toLocaleString()} had no live measurement. Among registrants with a live measurement, ${confirmed_live.toLocaleString()} attended (${replayWatched(measured_live_attendance_fraction)}).`;
            for (const attendee of result.attendees) {
                const row = rows.insertRow();
                row.insertCell().textContent = [attendee.answers.first_name, attendee.answers.last_name].filter(Boolean).join(" ");
                row.insertCell().textContent = attendee.email;
                row.insertCell().textContent = attendee.registered === null ? "Unknown" : new Date(attendee.registered * 1000).toLocaleString();
                row.insertCell().textContent = sourceNames[attendee.source] ?? attendee.source;
                row.insertCell().textContent = watchTime(attendee.watch_time?.live_seconds);
                row.insertCell().textContent = watchTime(attendee.watch_time?.replay_seconds);
                row.insertCell().textContent = replayWatched(attendee.watch_time?.replay_watched_fraction);
                row.insertCell().textContent = attendee.watch_time?.plays.toLocaleString() ?? "—";
            }
            prev.disabled = page === 0;
            next.disabled = page + pageSize >= result.total;
            status.textContent = result.attendees.length ? `${page + 1}–${page + result.attendees.length} of ${result.total} attendees.`
                : "No matching attendees.";
        }
        catch (error) {
            if (ticket === generation)
                status.textContent = error.message;
        }
    }
    const chooseHubSpot = setupHubSpot(request, () => void load(0));
    const chooseMarketo = setupMarketo(request);
    const chooseMailchimp = setupMailchimp(request);
    const chooseMarketoImport = setupMarketoImport(request, () => void load(0));
    const chooseSalesforceImport = setupSalesforceImport(request, () => void load(0));
    panel.addEventListener("toggle", () => {
        if (panel.open)
            void load(page);
    });
    form.onsubmit = event => {
        event.preventDefault();
        filter = String(new FormData(form).get("email") ?? "");
        void load(0);
    };
    prev.onclick = () => void load(Math.max(0, page - pageSize));
    next.onclick = () => void load(page + pageSize);
    exportCsv.onclick = async () => {
        const selected = base;
        try {
            await download(base + "/registration/export", `cueporch-attendees-${occurrence}.csv`);
        }
        catch (error) {
            if (selected === base)
                status.textContent = error.message;
        }
    };
    exportAttendance.onclick = async () => {
        const selected = base;
        try {
            await download(base + "/registration/export?summary=1", `cueporch-live-attendance-${occurrence}.csv`);
        }
        catch (error) {
            if (selected === base)
                status.textContent = error.message;
        }
    };
    return (event, opens) => {
        const selected = `/api/live-events/${event}/${opens}`;
        if (base === selected)
            return;
        generation++;
        occurrence = opens;
        base = selected;
        chooseHubSpot(base);
        chooseMarketo(base, event);
        chooseMailchimp(base, event);
        chooseMarketoImport(base, event);
        chooseSalesforceImport(base);
        filter = "";
        page = 0;
        attendanceSummary.textContent = "";
        panel.open = false;
        form.reset();
        rows.replaceChildren();
        prev.disabled = next.disabled = true;
        status.textContent = "";
    };
}
