export function setupEventMail(request) {
    const panel = document.querySelector("#eventMailSettings");
    const form = document.querySelector("#eventMailForm");
    const fields = form.querySelector("fieldset");
    const relay = document.querySelector("#eventMailRelay");
    const deliveries = document.querySelector("#eventMailDeliveries");
    const status = document.querySelector("#eventMailStatus");
    const confirmation = form.elements.namedItem("confirmation");
    const reminders = form.elements.namedItem("reminders");
    const followUp = form.elements.namedItem("followUp");
    const fromName = form.elements.namedItem("fromName");
    const footer = form.elements.namedItem("footer");
    const accent = form.elements.namedItem("emailAccent");
    const logoSource = form.elements.namedItem("logoSource");
    const kind = form.elements.namedItem("mailKind");
    const language = form.elements.namedItem("mailLanguage");
    const subject = form.elements.namedItem("mailSubject");
    const message = form.elements.namedItem("mailBody");
    const previewButton = form.querySelector("#previewWebinarEmail");
    const preview = form.querySelector("#webinarEmailPreview");
    const previewLogo = preview.querySelector("[data-preview-logo]");
    let event;
    let revision;
    let generation = 0;
    let copy = {};
    function displayCopy() {
        const current = copy[language.value]?.[kind.value];
        subject.value = current?.subject ?? "";
        message.value = current?.body ?? "";
        preview.hidden = true;
    }
    function saveCopy() {
        (copy[language.value] ??= {})[kind.value] = { subject: subject.value, body: message.value };
        preview.hidden = true;
    }
    function payload() {
        const values = reminders.value.trim() ? reminders.value.split(",").map(value => value.trim()) : [];
        if (values.some(value => !/^\d+$/.test(value))) {
            status.textContent = "Enter each reminder as a whole number of minutes.";
            return null;
        }
        return { confirmation: confirmation.checked, reminder_minutes: values.map(Number),
            follow_up_hours: followUp.value ? Number(followUp.value) : null, from_name: fromName.value,
            footer: footer.value, messages: copy, accent: accent.value, logo_source: logoSource.value };
    }
    async function update(method = "GET", body) {
        if (!event)
            return;
        const ticket = ++generation;
        fields.disabled = true;
        status.textContent = "";
        try {
            const result = await request(`/api/live-events/${event}/registration/email`, method, body);
            if (ticket !== generation)
                return;
            revision = result.revision;
            confirmation.checked = result.settings.confirmation;
            reminders.value = result.settings.reminder_minutes.join(", ");
            followUp.value = result.settings.follow_up_hours?.toString() ?? "";
            fromName.value = result.settings.from_name ?? "";
            footer.value = result.settings.footer ?? "";
            accent.value = result.settings.accent ?? "";
            logoSource.value = result.settings.logo_source ?? "workspace";
            copy = result.settings.messages ?? {};
            displayCopy();
            relay.textContent = result.ready ? "The secure workspace mail relay is configured."
                : "Configure the public HTTPS address and secure mail relay before enabling emails.";
            const { queued = 0, accepted = 0, failed = 0, canceled = 0 } = result.deliveries;
            deliveries.textContent = `${queued} queued, ${accepted} accepted by the relay, ${failed} failed, ${canceled} canceled.`;
            fields.disabled = false;
            if (method === "PUT")
                status.textContent = "Webinar email settings saved.";
        }
        catch (error) {
            if (ticket !== generation)
                return;
            fields.disabled = method === "GET";
            status.textContent = error.message;
        }
    }
    panel.addEventListener("toggle", () => {
        if (panel.open)
            void update();
    });
    form.addEventListener("submit", evt => {
        evt.preventDefault();
        if (fields.disabled)
            return;
        const settings = payload();
        if (settings)
            void update("PUT", { revision, settings });
    });
    kind.addEventListener("change", displayCopy);
    language.addEventListener("change", displayCopy);
    subject.addEventListener("input", saveCopy);
    message.addEventListener("input", saveCopy);
    form.addEventListener("input", () => { preview.hidden = true; });
    previewButton.addEventListener("click", async () => {
        const settings = payload();
        if (!event || !settings || !form.reportValidity())
            return;
        const ticket = ++generation;
        status.textContent = "";
        preview.hidden = true;
        fields.disabled = true;
        try {
            const result = await request(`/api/live-events/${event}/registration/email/preview`, "POST", { settings, kind: kind.value, language: language.value });
            if (ticket !== generation)
                return;
            preview.querySelector("[data-preview-sender]").textContent = result.sender ?? "Workspace sender";
            preview.querySelector("[data-preview-subject]").textContent = result.subject;
            preview.querySelector("[data-preview-body]").textContent = result.body;
            previewLogo.hidden = !result.logo;
            if (result.logo)
                previewLogo.src = result.logo;
            else
                previewLogo.removeAttribute("src");
            preview.style.borderTop = result.accent ? `6px solid ${result.accent}` : "";
            preview.hidden = false;
        }
        catch (error) {
            if (ticket === generation)
                status.textContent = error.message;
        }
        finally {
            if (ticket === generation)
                fields.disabled = false;
        }
    });
    return (next) => {
        if (event === next)
            return;
        event = next;
        generation++;
        panel.open = false;
        fields.disabled = true;
        preview.hidden = true;
        relay.textContent = "";
        deliveries.textContent = "";
        status.textContent = "";
    };
}
