import { saveEmbedMap } from "./embed_map.js";
import { activeOperatorCredential, checked, operatorAuthHeaders } from "./team_api.js";
const key = document.querySelector("input#key");
key.value = sessionStorage.getItem("cueporchOperator") || "";
const activeCredential = () => activeOperatorCredential(key);
const source = document.querySelector("input#source");
const inventory = document.querySelector("button#inventory");
const transfer = document.querySelector("button#transfer");
const rows = document.querySelector("tbody#rows");
const folderIssue = document.querySelector("#migrationFolderIssue");
const folderDetails = document.querySelector("#migrationFolders");
const folderSummary = document.querySelector("#migrationFolderSummary");
const folderList = document.querySelector("#migrationFolderList");
const showcases = document.querySelector("#showcaseInventory");
const showcaseIssue = document.querySelector("#showcaseInventoryIssue");
const showcaseRows = document.querySelector("#showcaseInventoryRows");
const groups = document.querySelector("#groupInventory");
const groupIssue = document.querySelector("#groupInventoryIssue");
const groupRows = document.querySelector("#groupInventoryRows");
const liveEvents = document.querySelector("#liveEventInventory");
const liveEventIssue = document.querySelector("#liveEventInventoryIssue");
const liveEventList = document.querySelector("#liveEventInventoryList");
const seriesPanel = document.querySelector("#migrationEventSeries");
const seriesTemplate = document.querySelector("#migrationEventSeriesTemplate");
const seriesForm = document.querySelector("#migrationEventSeriesForm");
const seriesFile = seriesForm.querySelector('input[name="definition"]');
const seriesSubmit = seriesForm.querySelector('button[type="submit"]');
const seriesList = document.querySelector("#migrationEventSeriesList");
const seriesStatus = document.querySelector("#migrationEventSeriesStatus");
const seriesDiscover = document.querySelector("#migrationEventSeriesDiscover");
const creatorProfile = document.querySelector("#migrationCreatorProfile");
const cutover = document.querySelector("#migrationCutover");
const exportMap = document.querySelector("#migrationExportMap");
const exportReconciliation = document.querySelector("#migrationExportReconciliation");
const exportResources = document.querySelector("#migrationExportResources");
const exportDispositions = document.querySelector("#migrationExportDispositions");
const cutoverStatus = document.querySelector("#migrationCutoverStatus");
const dispositionSummary = document.querySelector("#migrationDispositionSummary");
const accountFormStatus = document.querySelector("#migrationAccountFormStatus");
const accountFormTemplate = document.querySelector("#migrationAccountFormTemplate");
const accountFormFile = document.querySelector("#migrationAccountFormFile");
const accountFormLoad = document.querySelector("#migrationAccountFormLoad");
const catalogColumn = document.querySelector("#migrationCatalogColumn");
const restoreCatalog = document.querySelector("#migrationRestoreCatalog");
const undoCatalog = document.querySelector("#migrationUndoCatalog");
const catalogStatus = document.querySelector("#migrationCatalogStatus");
let catalogBusy = false;
const catalogLabels = {
    ready: "Ready", existing: "Public", pending: "Waiting for approval",
    local: "Managed in Library", unavailable: "Unavailable",
};
const summary = document.querySelector("#migrationSummary");
const pagination = document.querySelector("#migrationPages");
const pageNumber = document.querySelector("#migrationPageNumber");
const previousPage = document.querySelector("#migrationPreviousPage");
const nextPage = document.querySelector("#migrationNextPage");
let currentPage = 1;
let migrationFocusReturn = null;
const mediaIssueLabels = {
    incomplete_media: "Incomplete download",
    invalid_source_checksum: "Invalid Vimeo checksum",
    source_checksum_mismatch: "Download did not match the Vimeo checksum",
    media_connection_interrupted: "Media connection interrupted",
    image_too_large: "Image exceeds the transfer limit",
    invalid_image_type: "Unsupported image format",
    unexpected_logo_origin: "Image source is unavailable",
    logo_redirect_limit: "Too many image redirects",
    invalid_adaptive_playlist: "Invalid Vimeo adaptive playlist",
    invalid_dash_manifest: "Invalid Vimeo DASH manifest",
    unsupported_dash_manifest: "Encrypted or unsupported Vimeo DASH manifest",
    unsupported_adaptive_playlist: "Encrypted or unsupported Vimeo adaptive playlist",
    adaptive_recording_not_complete: "Vimeo adaptive recording is unfinished",
    adaptive_playlist_too_large: "Vimeo adaptive playlist exceeds the transfer limit",
    adaptive_recording_too_large: "Vimeo adaptive recording exceeds the transfer limit",
    unexpected_adaptive_media_origin: "Vimeo adaptive media redirected outside the permitted media origin",
    adaptive_redirect_limit: "Too many Vimeo adaptive media redirects",
    adaptive_media_processing_failed: "Could not create an MP4 playback copy from Vimeo adaptive media",
};
const headers = (method = "POST") => operatorAuthHeaders(activeCredential(), { "Content-Type": "application/json" }, method);
function selectedCatalogIds() {
    return Array.from(rows.querySelectorAll('input[name="migrationCatalog"]:checked'), (input) => input.value);
}
function selectedUndoRevisions() {
    const selected = rows.querySelectorAll('input[name="migrationUndoCatalog"]:checked');
    return Object.fromEntries(Array.from(selected, (input) => [input.value, input.dataset.revision]));
}
function updateRestoreCatalog() {
    restoreCatalog.disabled = cutover.hidden || catalogBusy || selectedCatalogIds().length === 0;
    undoCatalog.disabled = cutover.hidden || catalogBusy || !Object.keys(selectedUndoRevisions()).length;
}
async function run(dry) {
    migrationFocusReturn = dry ? inventory : transfer;
    inventory.disabled = transfer.disabled = true;
    cutover.hidden = true;
    creatorProfile.hidden = true;
    cutoverStatus.textContent = "";
    catalogStatus.textContent = "";
    updateRestoreCatalog();
    summary.textContent = "";
    pagination.hidden = true;
    currentPage = 1;
    statusBox.textContent = "Starting migration request…";
    try {
        const response = await fetch("/api/migration", {
            method: "POST",
            headers: headers(),
            body: JSON.stringify({ dry_run: dry, token: source.value }),
        });
        if (!response.ok)
            throw new Error(`Request failed (${response.status})`);
        await poll();
    }
    catch (error) {
        failed(error, migrationFocusReturn);
    }
}
const statusBox = document.querySelector("p#status");
function failed(error, returnFocus = migrationFocusReturn) {
    inventory.disabled = transfer.disabled = false;
    statusBox.textContent = error instanceof Error ? error.message : String(error);
    if (returnFocus?.isConnected && !returnFocus.disabled &&
        (document.activeElement === document.body || document.activeElement === document.documentElement)) {
        returnFocus.focus();
    }
    migrationFocusReturn = null;
}
function renderSeries(items) {
    if (!items.length) {
        const row = document.createElement("li");
        row.textContent = "No Event Series discovered or imported yet. Choose Discover series from Vimeo or import an operator-supplied Event Series inventory JSON file.";
        seriesList.replaceChildren(row);
        return;
    }
    seriesList.replaceChildren(...items.map(item => {
        const row = document.createElement("li");
        row.textContent = `${item.title} · ${item.source_id} · ${item.state} · ${item.event_count} listed events`;
        if (item.missing.length)
            row.append(` · Unmapped Vimeo event IDs ${item.missing.join(", ")}`);
        if (item.detail)
            row.append(` · ${item.detail}`);
        if (item.target) {
            const link = document.createElement("a");
            link.href = "/operator/event-series?series=" + encodeURIComponent(item.target);
            link.textContent = "Open destination series";
            row.append(" · ", link);
        }
        return row;
    }));
}
seriesForm.onsubmit = async (event) => {
    event.preventDefault();
    const file = seriesFile.files?.[0];
    if (seriesSubmit.disabled || !file)
        return;
    seriesSubmit.disabled = true;
    seriesStatus.textContent = "";
    try {
        if (file.size > 128 * 1024)
            throw new Error("An Event Series inventory can be up to 128 KB.");
        const definition = JSON.parse(await file.text());
        const response = await checked(await fetch("/api/migration/event-series", {
            method: "POST", headers: headers(), body: JSON.stringify(definition),
        }));
        const result = await response.json();
        renderSeries(result.series);
        seriesFile.value = "";
        seriesStatus.textContent = "Event Series inventory saved. CuePorch creates a private series only when membership is complete and every listed event is mapped.";
    }
    catch (error) {
        seriesStatus.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        seriesSubmit.disabled = false;
    }
};
seriesDiscover.onclick = async () => {
    if (seriesDiscover.disabled)
        return;
    seriesDiscover.disabled = true;
    seriesStatus.textContent = "Discovering Vimeo Event Series…";
    try {
        const response = await checked(await fetch("/api/migration/event-series/discover", {
            method: "POST", headers: headers(), body: JSON.stringify({ token: source.value }),
        }));
        const result = await response.json();
        renderSeries(result.series);
        const discovery = result.discovery;
        const issues = (discovery.issues || []).filter(issue => issue !== discovery.detail);
        const extra = issues.length ? " " + issues.join(" ") : "";
        seriesStatus.textContent = discovery.state === "unavailable"
            ? `Automatic Vimeo Event Series discovery unavailable. ${discovery.detail}${extra}`
            : `${discovery.detail}${extra}`;
    }
    catch (error) {
        seriesStatus.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        seriesDiscover.disabled = false;
    }
};
async function createGroupDraft(sourceId, button) {
    button.disabled = true;
    groupIssue.textContent = "";
    try {
        const response = await fetch("/api/migration/groups/" + encodeURIComponent(sourceId), {
            method: "POST",
            headers: headers(),
            body: JSON.stringify({ confirm: "create-private-draft" }),
        });
        const result = await response.json().catch(() => null);
        if (!response.ok) {
            throw new Error(result?.message || result?.detail ||
                `Could not create the private draft (${response.status})`);
        }
        await poll();
        groupIssue.hidden = false;
        groupIssue.textContent = result?.created
            ? "Private draft created. It is members-only and has no members."
            : "The saved private draft is unchanged.";
    }
    catch (error) {
        groupIssue.hidden = false;
        groupIssue.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        button.disabled = false;
    }
}
const manualLabels = {
    "manual recreation": "Manual recreation",
    "owner input needed": "Owner input needed",
    "not migrating": "Not migrating",
};
function manualDispositionEditor(sourceId, current) {
    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = current
        ? `Manual follow-up: ${manualLabels[current.disposition] || current.disposition}`
        : "Record manual follow-up";
    details.append(summary);
    if (current) {
        const saved = document.createElement("p");
        saved.textContent = current.note;
        const source = document.createElement("p");
        source.textContent = `Source: ${current.source_uri}`;
        details.append(saved, source);
        const clear = document.createElement("button");
        clear.type = "button";
        clear.textContent = "Clear manual follow-up";
        clear.onclick = async () => {
            clear.disabled = true;
            groupIssue.hidden = false;
            groupIssue.textContent = "";
            try {
                const response = await fetch(`/api/migration/dispositions/group/${encodeURIComponent(sourceId)}`, { method: "DELETE", headers: headers() });
                const result = await response.json().catch(() => null);
                if (!response.ok) {
                    throw new Error(result?.message || result?.detail ||
                        `Could not clear the manual follow-up (${response.status})`);
                }
                await poll();
                groupIssue.textContent = "Manual follow-up cleared. The source state was not changed.";
            }
            catch (error) {
                groupIssue.textContent = error instanceof Error ? error.message : String(error);
            }
            finally {
                clear.disabled = false;
            }
        };
        details.append(clear);
    }
    const form = document.createElement("form");
    const dispositionLabel = document.createElement("label");
    dispositionLabel.textContent = "Disposition";
    const disposition = document.createElement("select");
    disposition.name = "disposition";
    for (const [value, label] of Object.entries(manualLabels)) {
        const option = document.createElement("option");
        option.value = value;
        option.textContent = label;
        option.selected = value === current?.disposition;
        disposition.append(option);
    }
    dispositionLabel.append(disposition);
    const noteLabel = document.createElement("label");
    noteLabel.textContent = "Follow-up note";
    const note = document.createElement("textarea");
    note.name = "note";
    note.rows = 2;
    note.maxLength = 1000;
    note.required = true;
    note.value = current?.note || "";
    noteLabel.append(note);
    const save = document.createElement("button");
    save.type = "submit";
    save.textContent = current ? "Update manual follow-up" : "Save manual follow-up";
    const status = document.createElement("p");
    status.setAttribute("role", "status");
    form.append(dispositionLabel, noteLabel, save, status);
    form.onsubmit = async (event) => {
        event.preventDefault();
        save.disabled = true;
        status.textContent = "";
        try {
            const response = await fetch(`/api/migration/dispositions/group/${encodeURIComponent(sourceId)}`, {
                method: "POST",
                headers: headers(),
                body: JSON.stringify({ disposition: disposition.value, note: note.value }),
            });
            const result = await response.json().catch(() => null);
            if (!response.ok) {
                throw new Error(result?.message || result?.detail ||
                    `Could not save the manual follow-up (${response.status})`);
            }
            await poll();
            groupIssue.hidden = false;
            groupIssue.textContent = "Manual follow-up saved. It does not mark the source as transferred or complete.";
        }
        catch (error) {
            status.textContent = error instanceof Error ? error.message : String(error);
        }
        finally {
            save.disabled = false;
        }
    };
    details.append(form);
    return details;
}
async function poll(page = currentPage) {
    const r = await fetch("/api/migration?page=" + page, { headers: headers() });
    if (!r.ok)
        throw new Error(`Could not read migration progress (${r.status})`);
    const data = await r.json();
    const active = data.state === "running" || data.state === "waiting";
    inventory.disabled = transfer.disabled = active;
    if (!active && migrationFocusReturn) {
        const returnFocus = migrationFocusReturn;
        migrationFocusReturn = null;
        if (!returnFocus.disabled &&
            (document.activeElement === document.body || document.activeElement === document.documentElement)) {
            returnFocus.focus();
        }
    }
    cutover.hidden = data.state !== "transferred";
    catalogColumn.hidden = cutover.hidden;
    if (data.disposition_summary) {
        const totals = data.disposition_summary.categories || {};
        dispositionSummary.textContent = `Disposition report: ${totals["migrated"] || 0} migrated · ` +
            `${totals["owner-export"] || 0} owner export · ${totals["reconstructed"] || 0} reconstructed · ` +
            `${totals["unavailable"] || 0} unavailable · ${data.disposition_summary.manual || 0} manual follow-ups`;
    }
    else {
        dispositionSummary.textContent = "";
    }
    if (data.source_account) {
        const accountTemplate = { version: 1, source: data.source_account + "/lead_capture_form", form: {
                email: "required", heading: "Register", description: "", privacy_url: "", fields: [],
            } };
        accountFormTemplate.href = "data:application/json;charset=utf-8," +
            encodeURIComponent(JSON.stringify(accountTemplate, null, 2));
        const imported = data.account_form;
        accountFormStatus.textContent = imported?.imported
            ? `Imported owner-supplied definition with ${imported.field_count} custom fields. Available as registration preset "${imported.preset_name}". Review its consent text before enabling registration.`
            : "No account lead-capture form imported yet.";
    }
    else {
        accountFormStatus.textContent = "";
    }
    creatorProfile.hidden = !data.profile_available;
    seriesPanel.hidden = active || !data.source_account;
    if (!seriesPanel.hidden) {
        const template = { version: 1, account: data.source_account, series: [
                { source_id: "", title: "", membership_complete: false, event_ids: [] },
            ] };
        seriesTemplate.href = "data:application/json;charset=utf-8," + encodeURIComponent(JSON.stringify(template, null, 2));
        renderSeries(data.event_series ?? []);
    }
    statusBox.textContent = data.state + (data.detail ? " · " + data.detail : "");
    if (data.counts) {
        const dispositions = Object.entries(data.counts).map(([name, count]) => `${count} ${name}`);
        summary.textContent = [`${data.total} videos`, ...dispositions,
            `${data.metadata_incomplete} with unavailable source metadata`,
            ...(data.review_inventory_incomplete ? [`${data.review_inventory_incomplete} with review inventory exceptions`] : []),
            ...(data.transfer_incomplete ? [`${data.transfer_incomplete} with media errors`] : []),
        ].join(" · ");
    }
    else {
        summary.textContent = typeof data.processed === "number"
            ? `${data.processed} of ${data.total} videos processed` : "";
    }
    currentPage = data.page || 1;
    pagination.hidden = !data.pages || data.pages < 2;
    pageNumber.textContent = `Page ${currentPage} of ${data.pages || 1}`;
    previousPage.disabled = currentPage <= 1;
    nextPage.disabled = currentPage >= (data.pages || 1);
    rows.replaceChildren();
    for (const w of data.works || []) {
        const row = rows.insertRow();
        const folder = w.source_folder_path ?? (w.source_folder_unavailable ? "Folder unavailable" : "Unfiled");
        for (const v of [w.title, w.source_id, folder, w.disposition, w.source_privacy])
            row.insertCell().textContent = v;
        const versions = w.version_recovery || [];
        const previousCuts = row.insertCell();
        if (!versions.length) {
            previousCuts.textContent = w.unavailable_metadata?.["/versions"] ? "Unavailable" : "None reported";
        }
        else {
            const needed = versions.filter(version => version.state === "owner_file_needed").length;
            const details = document.createElement("details");
            const summary = document.createElement("summary");
            summary.textContent = `${versions.length} previous ${versions.length === 1 ? "cut" : "cuts"}` +
                (needed ? ` · ${needed} ${needed === 1 ? "needs a file" : "need files"}` : "");
            const list = document.createElement("ul");
            for (const version of versions) {
                const item = document.createElement("li");
                const label = typeof version.number === "number" ? `Vimeo version ${version.number}` :
                    version.uri ? `Vimeo version ${version.uri.split("/").pop()}` : "Previous Vimeo cut";
                const status = version.state === "recovered" ? "Recovered" :
                    version.state === "available" ? "Available to transfer" :
                        version.state === "retained" ? "Already in Library" : "Owner file needed";
                item.textContent = [label, status, version.issue].filter(Boolean).join(" · ");
                if (version.text_tracks?.length) {
                    const trackList = document.createElement("ul");
                    const statusLabels = {
                        available: "Available to transfer",
                        recovered: "Recovered",
                        owner_file_needed: "Owner file needed",
                        inventory_unavailable: "Source inventory unavailable",
                        disabled: "Disabled on Vimeo",
                    };
                    for (const track of version.text_tracks) {
                        const trackItem = document.createElement("li");
                        trackItem.textContent = [
                            track.language,
                            track.kind,
                            statusLabels[track.state] ?? track.state,
                            track.issue,
                        ].filter(Boolean).join(" · ");
                        trackList.append(trackItem);
                    }
                    item.append(trackList);
                }
                list.append(item);
            }
            details.append(summary, list);
            previousCuts.append(details);
        }
        const audioRecovery = (w.audio_recovery ?? []);
        const audioCell = row.insertCell();
        if (!audioRecovery.length) {
            audioCell.textContent = "None reported";
        }
        else {
            const details = document.createElement("details");
            const summary = document.createElement("summary");
            summary.textContent = `${audioRecovery.length} audio result${audioRecovery.length === 1 ? "" : "s"}`;
            details.appendChild(summary);
            const stateLabels = { available: "Available to transfer", recovered: "Recovered", disabled: "Disabled on Vimeo", owner_file_needed: "Owner file needed", inventory_unavailable: "Source inventory unavailable" };
            for (const audio of audioRecovery) {
                const line = document.createElement("div");
                const lastSegment = audio.version_uri.split("/").pop() ?? audio.version_uri;
                line.textContent = [`Vimeo version ${lastSegment}`, audio.language, audio.kind, stateLabels[audio.state] ?? audio.state, audio.issue].filter(Boolean).join(" · ");
                details.appendChild(line);
            }
            audioCell.appendChild(details);
        }
        const review = w.source_review;
        const reviewCell = row.insertCell();
        reviewCell.textContent = review?.state === "available"
            ? (review.links.length
                ? `${review.links.length} Vimeo review ${review.links.length === 1 ? "link" : "links"}`
                : "None reported")
            : "Source settings unavailable";
        const reviewStatuses = {
            approved: "Approved", needs_review: "Needs review", in_progress: "In progress",
        };
        if (review?.availability_issue)
            reviewCell.textContent += ` · ${review.availability_issue}`;
        for (const issue of review?.issues ?? []) {
            const note = document.createElement("div");
            note.textContent = `Review link ${issue.source_position} · ${issue.detail}`;
            reviewCell.append(note);
        }
        if (review?.status && reviewStatuses[review.status]) {
            reviewCell.prepend(`${reviewStatuses[review.status]} · `);
        }
        const discussionCell = row.insertCell();
        const sourceDiscussion = w.source_viewer_comments;
        if (sourceDiscussion?.state !== 'available') {
            discussionCell.textContent = 'Source comments unavailable';
        }
        else if (sourceDiscussion.roots.length === 0) {
            discussionCell.textContent = 'None reported';
        }
        else {
            const details = document.createElement('details');
            const summary = document.createElement('summary');
            summary.textContent = sourceDiscussion.roots.length + (sourceDiscussion.roots.length === 1 ? ' viewer thread' : ' viewer threads');
            details.appendChild(summary);
            const rootsList = document.createElement('ol');
            for (const root of sourceDiscussion.roots) {
                const li = document.createElement('li');
                li.textContent = root.author + ': ' + root.body;
                const repliesList = document.createElement('ol');
                for (const reply of root.replies) {
                    const rli = document.createElement('li');
                    rli.textContent = reply.author + ': ' + reply.body;
                    repliesList.appendChild(rli);
                }
                if (root.replies.length > 0)
                    li.appendChild(repliesList);
                if (!root.replies_available) {
                    li.appendChild(document.createTextNode(' (reply inventory incomplete)'));
                }
                rootsList.appendChild(li);
            }
            details.appendChild(rootsList);
            discussionCell.appendChild(details);
        }
        const exceptions = [
            ...Object.entries(w.unavailable_metadata || {}).map(([resource, status]) => `${resource.slice(1)} (${status})`),
            ...(w.transfer_issues || []).map((issue) => `${issue.role} (${issue.reason ? mediaIssueLabels[issue.reason] || "Transfer failed" : `HTTP ${issue.http_status}`})`),
            ...(w.chapter_picture_issues || [])
                .filter((issue) => issue.reason || issue.http_status)
                .map((issue) => `Chapter thumbnail (${issue.reason ? mediaIssueLabels[issue.reason] || "Transfer failed" : `HTTP ${issue.http_status}`})`),
            ...(w.source_embed_logo_issue && (w.source_embed_logo_issue.reason || w.source_embed_logo_issue.http_status)
                ? [`Embed logo (${w.source_embed_logo_issue.reason ? mediaIssueLabels[w.source_embed_logo_issue.reason] || "Transfer failed" : `HTTP ${w.source_embed_logo_issue.http_status}`})`]
                : []),
        ];
        row.insertCell().textContent = exceptions.join(", ") || "None reported";
        if (!catalogColumn.hidden) {
            const cell = row.insertCell();
            const candidate = w.catalog;
            const revision = w.catalog_restore_revision;
            if (candidate?.state === "ready" || revision) {
                const checkbox = document.createElement("input");
                checkbox.type = "checkbox";
                checkbox.name = revision ? "migrationUndoCatalog" : "migrationCatalog";
                checkbox.value = w.id;
                if (revision)
                    checkbox.dataset.revision = revision;
                checkbox.setAttribute("aria-label", `${revision ? "Undo" : "Restore"} public listing for ${w.title}`);
                cell.append(checkbox, " ");
            }
            cell.append(catalogLabels[candidate?.state] || "—");
            if (candidate?.issue)
                cell.append(" · ", candidate.issue);
        }
    }
    updateRestoreCatalog();
    const folders = data.folders || [];
    folderIssue.textContent = data.folder_issue || "";
    folderIssue.hidden = !data.folder_issue;
    folderDetails.hidden = !folders.length;
    folderSummary.textContent = `${folders.length} source ${folders.length === 1 ? "folder" : "folders"}`;
    folderList.replaceChildren();
    for (const folder of folders) {
        const item = document.createElement("li");
        item.textContent = folder.path;
        folderList.append(item);
    }
    const collections = [...(data.showcases || []), ...(data.channels || [])];
    const issue = [data.showcase_issue, data.channel_issue].filter(Boolean).join(" ");
    showcases.hidden = !collections.length && !issue;
    showcaseIssue.textContent = issue;
    showcaseRows.replaceChildren();
    for (const collection of collections) {
        const row = showcaseRows.insertRow();
        for (const value of [collection.kind === "channel" ? "Channel · " + collection.title : collection.title, collection.source_visibility, String(collection.members.length), collection.missing.join(", ")]) {
            row.insertCell().textContent = value;
        }
        const target = row.insertCell();
        if (collection.target) {
            const link = document.createElement("a");
            link.href = "/operator/showcases?select=" + encodeURIComponent(collection.target);
            link.textContent = collection.kind === "channel" ? "Open channel" : "Open showcase";
            target.append(link);
            if (typeof collection.destination_member_count === "number") {
                target.append(` · ${collection.destination_member_count} of ${collection.members.length + collection.missing.length} source videos in destination`);
            }
        }
        else {
            target.textContent = data.state === "transferred" ? "Removed locally" : "Private on transfer";
        }
        if (collection.source_logo_available)
            target.append(" Logo available to transfer.");
        else if (collection.source_logo)
            target.append(" Logo recovered.");
        if (collection.source_channel_cover_available)
            target.append(" Thumbnail available to transfer.");
        else if (collection.source_channel_cover)
            target.append(" Thumbnail recovered.");
        if (collection.source_channel_header_available)
            target.append(" Header available to transfer.");
        else if (collection.source_channel_header)
            target.append(" Header recovered.");
        if (collection.issues.length)
            target.append(" " + collection.issues.join(" "));
    }
    const sourceGroups = data.groups || [];
    groupIssue.textContent = data.group_issue || "";
    groupIssue.hidden = !data.group_issue;
    groups.hidden = !sourceGroups.length && !data.group_issue;
    groupRows.replaceChildren();
    const draftLabels = {
        "sign in to create": "Sign in to Watch to create",
        "source video list incomplete": "Video list incomplete",
        "ready after transfer": "Transfer videos before creating",
        "saved private draft": "Private draft saved",
        "saved draft owned by another viewer": "Draft owned by another viewer",
        "removed locally": "Draft removed locally",
    };
    for (const group of sourceGroups) {
        const row = groupRows.insertRow();
        const title = row.insertCell();
        const link = document.createElement("a");
        link.href = group.source_url;
        link.rel = "noreferrer";
        link.textContent = group.title;
        title.append(link);
        const listed = typeof group.source_video_count === "number"
            ? `${group.source_members.length} of ${group.source_video_count}`
            : String(group.source_members.length);
        for (const value of [
            group.source_visibility,
            String(group.source_member_count ?? "Not listed"),
            listed,
            group.missing.join(", "),
        ])
            row.insertCell().textContent = value;
        const target = row.insertCell();
        const recreation = group.recreation || {};
        if (recreation.destination && recreation.action === "open") {
            const draft = document.createElement("a");
            draft.href = "/groups/" + encodeURIComponent(recreation.destination.slug);
            draft.textContent = "Open saved private draft";
            target.append(draft);
            const note = document.createElement("p");
            note.textContent = `Members only · ${recreation.destination.video_count} group videos`;
            target.append(note);
        }
        else if (recreation.action === "create") {
            const create = document.createElement("button");
            create.type = "button";
            create.textContent = "Create private draft";
            create.addEventListener("click", () => createGroupDraft(group.source_id, create));
            target.append(create);
        }
        else {
            target.textContent = draftLabels[recreation.state] || recreation.state ||
                (group.membership_complete ? "Ready for review" : "Inventory incomplete");
        }
        if (group.issues.length)
            target.append(" " + group.issues.join(" "));
        const rules = recreation.source_rules || {};
        const ruleText = Object.entries(rules).map(([name, value]) => `${name}=${value}`).join(", ");
        if (ruleText) {
            const details = document.createElement("details");
            const summary = document.createElement("summary");
            summary.textContent = "Source access rules (not copied)";
            const content = document.createElement("p");
            content.textContent = ruleText;
            details.append(summary, content);
            target.append(details);
        }
        if (recreation.changed?.length) {
            const note = document.createElement("p");
            note.textContent = "Source changed since this draft was saved: " +
                recreation.changed.join(", ") + ". The draft was not changed.";
            target.append(note);
        }
        target.append(manualDispositionEditor(group.source_id, group.manual_disposition));
    }
    const archives = data.live_event_archives || [];
    liveEvents.hidden = !archives.length && !data.live_event_archives_issue;
    liveEventIssue.textContent = data.live_event_archives_issue || "";
    liveEventList.replaceChildren();
    for (const event of archives) {
        const details = document.createElement("details");
        const summary = document.createElement("summary");
        summary.textContent = `${event.title} · Vimeo event ${event.source_id} · ${event.source_visibility}`;
        details.append(summary);
        const link = document.createElement("a");
        link.textContent = event.target ? "Open saved event" : "Set up in Live Events";
        link.href = event.target ? "/operator/live-events?event=" + encodeURIComponent(event.target)
            : "/operator/live-events?create=1&vimeoEvent=" + encodeURIComponent(event.source_id);
        details.append(link);
        if (event.issues.length || !event.recordings.length) {
            const issue = document.createElement("p");
            issue.textContent = event.issues.length ? event.issues.join(" ") : "No recordings reported.";
            details.append(issue);
        }
        if (event.recordings.length) {
            const list = document.createElement("ul");
            for (const recording of event.recordings) {
                const item = document.createElement("li");
                const name = recording.title ? `${recording.title} · ` : "";
                item.append(`${name}Vimeo video ${recording.source_id} · `);
                if (recording.streamed_on) {
                    const date = new Date(recording.streamed_on.replace(/(\.\d{3})\d+(?=\+00:00$)/, "$1"));
                    if (Number.isFinite(date.getTime())) {
                        const time = document.createElement("time");
                        time.dateTime = date.toISOString();
                        time.title = recording.streamed_on;
                        time.textContent = date.toLocaleString(undefined, { timeZoneName: "short" });
                        item.append("Originally streamed ", time, " · ");
                    }
                }
                if (recording.target) {
                    const link = document.createElement("a");
                    link.href = "/operator/videos/" + encodeURIComponent(recording.target);
                    link.textContent = "Open in Library";
                    item.append(link);
                }
                else {
                    item.append(data.state !== "transferred" && recording.work ?
                        "In source inventory" : "Owner file or video access needed");
                }
                if (recording.replays?.length) {
                    const replays = document.createElement("ul");
                    for (const replay of recording.replays) {
                        const entry = document.createElement("li");
                        const time = document.createElement("time");
                        time.dateTime = replay.opens;
                        time.textContent = new Date(replay.opens).toLocaleString(undefined, { timeZoneName: "short" });
                        entry.append("Occurrence ", time, " · ", replay.state);
                        replays.append(entry);
                    }
                    item.append(replays);
                }
                else if (recording.replays && recording.target) {
                    item.append(" · Choose an occurrence in Live Events to attach the replay");
                }
                list.append(item);
            }
            details.append(list);
        }
        liveEventList.append(details);
    }
    if (active)
        setTimeout(() => void poll().catch(error => failed(error)), 750);
}
inventory.onclick = () => run(true);
transfer.onclick = () => run(false);
previousPage.onclick = () => void poll(currentPage - 1).catch(failed);
nextPage.onclick = () => void poll(currentPage + 1).catch(failed);
rows.onchange = updateRestoreCatalog;
restoreCatalog.onclick = async () => {
    if (restoreCatalog.disabled)
        return;
    const ids = selectedCatalogIds();
    catalogBusy = true;
    updateRestoreCatalog();
    catalogStatus.textContent = "Restoring public listings…";
    try {
        const response = await fetch("/api/migration/public-catalog", {
            method: "POST",
            headers: headers(),
            body: JSON.stringify({ works: ids }),
        });
        if (!response.ok)
            throw new Error(`Could not restore public listings (${response.status}).`);
        const result = await response.json();
        const published = result.items.filter((item) => item.state === "existing").length;
        const pending = result.items.filter((item) => item.state === "pending").length;
        catalogStatus.textContent = `${published} public · ${pending} pending · ${result.items.length - published - pending} skipped`;
        await poll();
    }
    catch (error) {
        catalogStatus.textContent = error instanceof Error ? error.message : "Could not restore public listings.";
    }
    finally {
        catalogBusy = false;
        updateRestoreCatalog();
    }
};
exportReconciliation.onclick = async () => {
    cutoverStatus.textContent = "Preparing reconciliation CSV…";
    exportReconciliation.disabled = true;
    try {
        const response = await fetch("/api/migration/reconciliation.csv", { headers: headers() });
        if (!response.ok)
            throw new Error(`Could not download reconciliation CSV (${response.status}).`);
        await saveEmbedMap(response, "cueporch-vimeo-reconciliation.csv");
        cutoverStatus.textContent = "Reconciliation CSV downloaded.";
    }
    catch (error) {
        cutoverStatus.textContent = error instanceof Error ? error.message : "Could not download reconciliation CSV.";
    }
    finally {
        exportReconciliation.disabled = false;
    }
};
undoCatalog.onclick = async () => {
    if (undoCatalog.disabled)
        return;
    const revisions = selectedUndoRevisions();
    catalogBusy = true;
    updateRestoreCatalog();
    catalogStatus.textContent = "Undoing public listings…";
    try {
        const response = await fetch("/api/migration/public-catalog", {
            method: "DELETE",
            headers: headers(),
            body: JSON.stringify({ revisions }),
        });
        if (!response.ok)
            throw new Error(`Could not undo public listings (${response.status}).`);
        const result = await response.json();
        const withdrawn = result.items.filter((item) => item.state === "private").length;
        catalogStatus.textContent = `${withdrawn} now private · ${result.items.length - withdrawn} skipped`;
        await poll();
    }
    catch (error) {
        catalogStatus.textContent = error instanceof Error ? error.message : "Could not undo public listings.";
    }
    finally {
        catalogBusy = false;
        updateRestoreCatalog();
    }
};
exportResources.onclick = async () => {
    cutoverStatus.textContent = "Preparing resource reconciliation CSV…";
    exportResources.disabled = true;
    try {
        const response = await fetch("/api/migration/resources.csv", { headers: headers() });
        if (!response.ok)
            throw new Error(`Could not download resource reconciliation CSV (${response.status}).`);
        await saveEmbedMap(response, "cueporch-vimeo-resources.csv");
        cutoverStatus.textContent = "Resource reconciliation CSV downloaded.";
    }
    catch (error) {
        cutoverStatus.textContent = error instanceof Error ? error.message : "Could not download resource reconciliation CSV.";
    }
    finally {
        exportResources.disabled = false;
    }
};
exportDispositions.onclick = async () => {
    cutoverStatus.textContent = "Preparing disposition report CSV…";
    exportDispositions.disabled = true;
    try {
        const response = await fetch("/api/migration/dispositions.csv", { headers: headers() });
        if (!response.ok)
            throw new Error(`Could not download disposition report CSV (${response.status}).`);
        await saveEmbedMap(response, "cueporch-vimeo-disposition-report.csv");
        cutoverStatus.textContent = "Disposition report CSV downloaded.";
    }
    catch (error) {
        cutoverStatus.textContent = error instanceof Error ? error.message : "Could not download disposition report CSV.";
    }
    finally {
        exportDispositions.disabled = false;
    }
};
accountFormLoad.onclick = async () => {
    accountFormLoad.disabled = true;
    try {
        const file = accountFormFile.files?.[0];
        if (!file)
            throw new Error("Choose a Vimeo account form definition JSON file.");
        let definition;
        try {
            definition = JSON.parse(await file.text());
        }
        catch {
            throw new Error("The account form definition is not valid JSON.");
        }
        const response = await fetch("/api/migration/account-form", {
            method: "POST", headers: headers(), body: JSON.stringify(definition),
        });
        const result = await response.json().catch(() => null);
        if (!response.ok) {
            throw new Error(result?.message || result?.detail ||
                `Could not load account form definition (${response.status}).`);
        }
        accountFormFile.value = "";
        await poll();
        accountFormStatus.textContent = `Account form definition imported with ${result?.field_count ?? 0} custom fields. ` +
            `Available as registration preset "${result?.preset_name ?? ""}". Review its consent text before enabling registration.`;
    }
    catch (error) {
        accountFormStatus.textContent = error instanceof Error ? error.message : "Could not load account form definition.";
    }
    finally {
        accountFormLoad.disabled = false;
    }
};
exportMap.onclick = async () => {
    exportMap.disabled = true;
    cutoverStatus.textContent = "";
    try {
        const response = await fetch("/api/embed-map.csv", { headers: headers() });
        if (!response.ok)
            throw new Error(`Could not download the embed map (${response.status}).`);
        await saveEmbedMap(response);
        cutoverStatus.textContent = "Embed map downloaded.";
    }
    catch (error) {
        cutoverStatus.textContent = error instanceof Error ? error.message : "Could not download the embed map.";
    }
    finally {
        exportMap.disabled = false;
    }
};
if (activeCredential()) {
    inventory.disabled = transfer.disabled = true;
    void poll().catch(failed);
}
