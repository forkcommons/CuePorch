type Request = <T>(path: string, method?: string, body?: object) => Promise<T>;
type Copy = Record<string, Record<string, {subject?: string; body?: string}>>;
interface WebinarEmail {
  ready: boolean;
  revision: string | null;
  settings: {confirmation: boolean; reminder_minutes: number[]; follow_up_hours: number | null; from_name?: string;
    footer?: string; messages?: Copy; accent?: string; logo_source?: string};
  deliveries: Partial<Record<"queued" | "accepted" | "failed" | "canceled", number>>;
}

export function setupEventMail(request: Request) {
  const panel = document.querySelector<HTMLDetailsElement>("#eventMailSettings")!;
  const form = document.querySelector<HTMLFormElement>("#eventMailForm")!;
  const fields = form.querySelector("fieldset")!;
  const relay = document.querySelector("#eventMailRelay")!;
  const deliveries = document.querySelector("#eventMailDeliveries")!;
  const status = document.querySelector("#eventMailStatus")!;
  const confirmation = form.elements.namedItem("confirmation") as HTMLInputElement;
  const reminders = form.elements.namedItem("reminders") as HTMLInputElement;
  const followUp = form.elements.namedItem("followUp") as HTMLInputElement;
  const fromName = form.elements.namedItem("fromName") as HTMLInputElement;
  const footer = form.elements.namedItem("footer") as HTMLTextAreaElement;
  const accent = form.elements.namedItem("emailAccent") as HTMLInputElement;
  const logoSource = form.elements.namedItem("logoSource") as HTMLSelectElement;
  const kind = form.elements.namedItem("mailKind") as HTMLSelectElement;
  const language = form.elements.namedItem("mailLanguage") as HTMLSelectElement;
  const subject = form.elements.namedItem("mailSubject") as HTMLInputElement;
  const message = form.elements.namedItem("mailBody") as HTMLTextAreaElement;
  const previewButton = form.querySelector<HTMLButtonElement>("#previewWebinarEmail")!;
  const preview = form.querySelector<HTMLElement>("#webinarEmailPreview")!;
  const previewLogo = preview.querySelector<HTMLImageElement>("[data-preview-logo]")!;
  let event: string | undefined;
  let revision: string | null;
  let generation = 0;
  let copy: Copy = {};

  function displayCopy() {
    const current = copy[language.value]?.[kind.value];
    subject.value = current?.subject ?? "";
    message.value = current?.body ?? "";
    preview.hidden = true;
  }

  function saveCopy() {
    (copy[language.value] ??= {})[kind.value] = {subject: subject.value, body: message.value};
    preview.hidden = true;
  }

  function payload() {
    const values = reminders.value.trim() ? reminders.value.split(",").map(value => value.trim()) : [];
    if (values.some(value => !/^\d+$/.test(value))) {
      status.textContent = "Enter each reminder as a whole number of minutes.";
      return null;
    }
    return {confirmation: confirmation.checked, reminder_minutes: values.map(Number),
      follow_up_hours: followUp.value ? Number(followUp.value) : null, from_name: fromName.value,
      footer: footer.value, messages: copy, accent: accent.value, logo_source: logoSource.value};
  }

  async function update(method = "GET", body?: object) {
    if (!event) return;
    const ticket = ++generation;
    fields.disabled = true;
    status.textContent = "";
    try {
      const result = await request<WebinarEmail>(`/api/live-events/${event}/registration/email`, method, body);
      if (ticket !== generation) return;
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
      const {queued = 0, accepted = 0, failed = 0, canceled = 0} = result.deliveries;
      deliveries.textContent = `${queued} queued, ${accepted} accepted by the relay, ${failed} failed, ${canceled} canceled.`;
      fields.disabled = false;
      if (method === "PUT") status.textContent = "Webinar email settings saved.";
    } catch (error) {
      if (ticket !== generation) return;
      fields.disabled = method === "GET";
      status.textContent = (error as Error).message;
    }
  }

  panel.addEventListener("toggle", () => {
    if (panel.open) void update();
  });
  form.addEventListener("submit", evt => {
    evt.preventDefault();
    if (fields.disabled) return;
    const settings = payload();
    if (settings) void update("PUT", {revision, settings});
  });
  kind.addEventListener("change", displayCopy);
  language.addEventListener("change", displayCopy);
  subject.addEventListener("input", saveCopy);
  message.addEventListener("input", saveCopy);
  form.addEventListener("input", () => { preview.hidden = true; });
  previewButton.addEventListener("click", async () => {
    const settings = payload();
    if (!event || !settings || !form.reportValidity()) return;
    const ticket = ++generation;
    status.textContent = "";
    preview.hidden = true;
    fields.disabled = true;
    try {
      const result = await request<{subject: string; body: string; sender: string | null;
        accent: string | null; logo: string | null}>(
        `/api/live-events/${event}/registration/email/preview`, "POST",
        {settings, kind: kind.value, language: language.value});
      if (ticket !== generation) return;
      preview.querySelector("[data-preview-sender]")!.textContent = result.sender ?? "Workspace sender";
      preview.querySelector("[data-preview-subject]")!.textContent = result.subject;
      preview.querySelector("[data-preview-body]")!.textContent = result.body;
      previewLogo.hidden = !result.logo;
      if (result.logo) previewLogo.src = result.logo;
      else previewLogo.removeAttribute("src");
      preview.style.borderTop = result.accent ? `6px solid ${result.accent}` : "";
      preview.hidden = false;
    } catch (error) {
      if (ticket === generation) status.textContent = (error as Error).message;
    } finally {
      if (ticket === generation) fields.disabled = false;
    }
  });

  return (next: string) => {
    if (event === next) return;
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
