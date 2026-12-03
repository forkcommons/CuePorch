export {};

const root = document.querySelector<HTMLElement>("[data-watch-report]");
if (root) {
  const work = root.dataset.watchReport ?? "";
  const form = root.querySelector<HTMLFormElement>("[data-watch-report-form]")!;
  const details = form.querySelector<HTMLTextAreaElement>("textarea[name=details]")!;
  const send = form.querySelector<HTMLButtonElement>("button[type=submit]")!;
  const receipt = root.querySelector<HTMLElement>("[data-watch-report-receipt]")!;
  const caseId = root.querySelector<HTMLElement>("[data-watch-report-case]")!;
  const caseKey = root.querySelector<HTMLElement>("[data-watch-report-key]")!;
  const copy = root.querySelector<HTMLButtonElement>("[data-watch-report-copy]")!;
  const status = root.querySelector<HTMLElement>("[data-watch-report-status]")!;
  const saved = () => `Case ${caseId.textContent} · Key ${caseKey.textContent}`;

  details.oninput = () => { send.disabled = !details.value.trim(); };

  form.onsubmit = async event => {
    event.preventDefault();
    send.disabled = true;
    status.textContent = "";
    try {
      const response = await fetch(
        `/api/works/${encodeURIComponent(work)}/complaints`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ details: details.value.trim() }),
        },
      );
      if (!response.ok) throw new Error(String(response.status));
      const data = (await response.json()) as { case: string; case_key: string };
      caseId.textContent = data.case;
      caseKey.textContent = data.case_key;
      form.hidden = true;
      receipt.hidden = false;
      copy.focus();
    } catch {
      status.textContent = root.dataset.reportFailed ?? "";
      send.disabled = false;
    }
  };

  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(saved());
      status.textContent = root.dataset.reportCopied ?? "";
    } catch {
      status.textContent = saved();
    }
  };
}
