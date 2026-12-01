import { checked } from "./team_api.js";
const labels = {
    queued: "Queued",
    waiting: "Waiting",
    sent: "Sent",
    submitted: "Submitted",
    pending_confirmation: "Pending confirmation",
    skipped: "Skipped",
    canceled: "Canceled",
    tracking_stopped: "Tracking stopped",
    problem: "Problem",
    unconfirmed: "Unconfirmed",
};
const providers = {
    "constant-contact": { name: "Constant Contact", id: "ConstantContact", destination: "list", namesRequired: true },
    "campaign-monitor": { name: "Campaign Monitor", id: "CampaignMonitor", destination: "list", namesRequired: true },
    keap: { name: "Keap", id: "Keap", destination: "tag", namesRequired: true },
    salesforce: { name: "Salesforce", id: "Salesforce", destination: "campaign", namesRequired: false },
    hubspot: { name: "HubSpot", id: "HubSpot", destination: "segment", namesRequired: false },
    marketo: { name: "Marketo", id: "Marketo", destination: "program", namesRequired: false },
};
async function request(credential, path, method = "GET", body) {
    const headers = {};
    const token = credential();
    if (token)
        headers.Authorization = `Bearer ${token}`;
    const mutation = method !== "GET";
    if (mutation) {
        headers["X-CuePorch-Integration"] = "1";
        if (body !== undefined)
            headers["Content-Type"] = "application/json";
    }
    const response = await checked(await fetch(path, {
        method,
        headers,
        body: mutation && body !== undefined ? JSON.stringify(body) : undefined,
    }));
    return response.json();
}
function receiptStatus(receipt, ready, provider) {
    const { name, destination, namesRequired } = providers[provider];
    let status;
    if (receipt.state === "stale") {
        status = `Reconnect ${name} and choose a ${destination} again.`;
    }
    else if (!receipt.available) {
        status = `Connect ${name} in Integrations.`;
    }
    else if (!ready) {
        status = namesRequired ? "Save an enabled registration form with first and last name fields."
            : "Save an enabled registration form.";
    }
    else if (receipt.state === "connected") {
        status = `${name} delivery is enabled.`;
    }
    else {
        status = `${name} delivery is off.`;
    }
    const counts = Object.entries(labels).flatMap(([key, label]) => receipt.states[key] ? [label + ": " + receipt.states[key]] : []);
    if (receipt.engagement === true) {
        const engagementStates = Object.entries(receipt.engagement_states ?? {});
        const engagementStatus = engagementStates.length
            ? `daily ${engagementStates.map(([state, count]) => `${state} ${count}`).join(" ")}`
            : "daily";
        return counts.length
            ? `${status} ${engagementStatus} ${counts.join(" ")}`
            : `${status} ${engagementStatus}`;
    }
    return counts.length ? `${status} ${counts.join(" ")}` : status;
}
export function setupLibraryListDelivery(panel, credential, isCurrent, provider) {
    const configuration = providers[provider];
    const prefix = "registration" + configuration.id;
    const control = (suffix) => panel.querySelector("#" + prefix + suffix);
    const load = control("Load");
    const more = provider === "campaign-monitor" ? null : control("More");
    const client = provider === "campaign-monitor" ? control("Client") : null;
    const picker = control("List");
    const subscription = provider === "hubspot" ? control("Subscription") : null;
    const company = provider === "salesforce" ? control("Company") : null;
    const engagement = provider === "salesforce" ? control("Engagement") : null;
    const save = control("Save");
    const reload = control("Refresh");
    const stop = control("Stop");
    const status = control("Status");
    let generation = 0;
    return async (endpoint, settings) => {
        const scope = ++generation;
        const active = () => generation === scope && isCurrent(endpoint);
        const ready = settings.enabled && (!configuration.namesRequired || (settings.first_name !== "off" && settings.last_name !== "off"));
        const lists = new Map();
        const subscriptions = new Map();
        let receipt;
        let nextCursor = null;
        let busy = false;
        let savedListVisible = true;
        if (client) {
            client.replaceChildren(new Option("Choose a client", ""));
            client.value = "";
        }
        function drawControls() {
            const disabled = busy || !receipt?.available || !ready;
            load.disabled = disabled;
            if (more) {
                more.hidden = nextCursor === null;
                more.disabled = disabled;
            }
            if (client)
                client.disabled = disabled;
            if (subscription)
                subscription.disabled = disabled || subscription.options.length <= 1;
            if (company)
                company.disabled = disabled;
            if (engagement)
                engagement.disabled = disabled || (!receipt?.engagement_available && !receipt?.engagement);
            picker.disabled = disabled || picker.options.length <= 1;
            save.disabled = disabled || !picker.value || (company !== null && !company.value.trim())
                || (subscription !== null && !subscription.value);
            reload.disabled = busy;
            stop.hidden = !receipt || receipt.state === "off";
            stop.disabled = busy;
        }
        function drawLists(selected) {
            const options = new Map(lists);
            if (savedListVisible && receipt?.list_id && receipt.list_name && !options.has(receipt.list_id)) {
                options.set(receipt.list_id, receipt.list_name);
            }
            picker.replaceChildren(new Option("Choose a " + configuration.destination, ""), ...Array.from(options, ([id, name]) => new Option(name, id)));
            picker.value = options.has(selected) ? selected : "";
        }
        function drawSubscriptions(selected) {
            if (!subscription)
                return;
            const options = new Map(subscriptions);
            if (receipt?.subscription && receipt.subscription_name && !options.has(receipt.subscription)) {
                options.set(receipt.subscription, receipt.subscription_name);
            }
            subscription.replaceChildren(new Option("Choose an email subscription", ""), ...Array.from(options, ([id, name]) => new Option(name, id)));
            subscription.value = options.has(selected) ? selected : "";
        }
        async function run(task) {
            if (!active() || busy)
                return;
            busy = true;
            drawControls();
            try {
                await task();
                if (active() && receipt)
                    status.textContent = receiptStatus(receipt, ready, provider);
            }
            catch (error) {
                if (active()) {
                    panel.hidden = false;
                    status.textContent = error instanceof Error ? error.message : String(error);
                }
            }
            finally {
                busy = false;
                if (active())
                    drawControls();
            }
        }
        async function readReceipt(method = "GET", body) {
            const updated = await request(credential, endpoint, method, body);
            if (!active())
                return;
            receipt = updated;
            if (company)
                company.value = receipt.company ?? "Individual";
            if (engagement) {
                engagement.checked = receipt.engagement === true;
            }
            savedListVisible = true;
            panel.hidden = !receipt.available && receipt.state === "off";
            drawLists(receipt.list_id ?? "");
            drawSubscriptions(receipt.subscription ?? "");
        }
        async function loadLists(cursor) {
            const query = cursor ? "?" + new URLSearchParams({ cursor }) : "";
            let page;
            if (provider === "hubspot") {
                const [data, types] = await Promise.all([
                    request(credential, "/api/integrations/hubspot/segments" + (cursor ? "?" + new URLSearchParams({ after: cursor }) : "")),
                    cursor ? null : request(credential, "/api/integrations/hubspot/subscriptions"),
                ]);
                if (!active())
                    return;
                if (types && subscription) {
                    subscriptions.clear();
                    for (const { id, name } of types.subscriptions)
                        subscriptions.set(id, name);
                    drawSubscriptions(subscription.value);
                }
                page = { lists: data.segments.filter(item => item.type === "MANUAL" || item.type === "SNAPSHOT"), next_cursor: data.after };
            }
            else if (provider === "marketo") {
                const data = await request(credential, "/api/integrations/marketo/programs" + (cursor ? "?" + new URLSearchParams({ offset: cursor }) : ""));
                page = { lists: data.programs.map(({ id, name }) => ({ id: String(id), name })),
                    next_cursor: data.next_offset === null ? null : String(data.next_offset) };
            }
            else {
                page = provider === "salesforce"
                    ? await request(credential, "/api/integrations/salesforce/campaigns" + query).then((result) => ({
                        lists: result.campaigns,
                        next_cursor: result.next_cursor,
                    }))
                    : await request(credential, (provider === "keap"
                        ? "/api/integrations/keap/tags"
                        : "/api/integrations/constant-contact/lists") + query);
            }
            if (!active())
                return;
            if (!cursor)
                lists.clear();
            for (const list of page.lists)
                lists.set(list.id, list.name);
            nextCursor = page.next_cursor;
            drawLists(picker.value);
        }
        async function loadClients() {
            const data = await request(credential, "/api/integrations/campaign-monitor/clients");
            if (!active() || !client)
                return;
            const previous = client.value;
            client.replaceChildren(new Option("Choose a client", ""), ...data.clients.map(({ id, name }) => new Option(name, id)));
            const keep = data.clients.some(({ id }) => id === previous);
            client.value = keep ? previous : "";
            if (previous && !keep) {
                lists.clear();
                nextCursor = null;
                savedListVisible = false;
                drawLists("");
            }
        }
        async function loadClientLists(clientId) {
            const data = await request(credential, "/api/integrations/campaign-monitor/clients/" + encodeURIComponent(clientId) + "/lists");
            if (!active() || !client || client.value !== clientId)
                return;
            lists.clear();
            for (const list of data.lists)
                lists.set(list.id, list.name);
            nextCursor = null;
            drawLists(picker.value);
        }
        panel.hidden = true;
        status.textContent = "";
        if (company)
            company.value = "Individual";
        lists.clear();
        nextCursor = null;
        savedListVisible = true;
        drawLists("");
        drawSubscriptions("");
        picker.onchange = drawControls;
        if (subscription)
            subscription.onchange = drawControls;
        if (company)
            company.oninput = drawControls;
        load.onclick = () => {
            if (provider === "campaign-monitor") {
                void run(() => loadClients());
            }
            else {
                void run(() => loadLists());
            }
        };
        if (more) {
            more.onclick = () => {
                const cursor = nextCursor;
                if (cursor)
                    void run(() => loadLists(cursor));
            };
        }
        if (client) {
            client.onchange = () => {
                const clientId = client.value;
                lists.clear();
                savedListVisible = false;
                nextCursor = null;
                drawLists("");
                if (clientId)
                    void run(() => loadClientLists(clientId));
                else
                    drawControls();
            };
        }
        save.onclick = () => {
            const listId = picker.value;
            if (!listId)
                return;
            const body = company
                ? { list_id: listId, company: company.value.trim() }
                : { list_id: listId };
            if (engagement && !engagement.disabled)
                body.engagement = engagement.checked;
            if (subscription)
                body.subscription = subscription.value;
            void run(() => readReceipt("PUT", body));
        };
        reload.onclick = () => void run(() => readReceipt());
        stop.onclick = () => void run(() => readReceipt("DELETE", {}));
        await run(() => readReceipt());
    };
}
