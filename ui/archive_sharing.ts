for (const panel of document.querySelectorAll<HTMLElement>("[data-archive-copy]")) {
  const field = panel.querySelector<HTMLInputElement | HTMLTextAreaElement>("input, textarea")!;
  const button = panel.querySelector("button")!;
  const status = panel.querySelector<HTMLElement>("[role=status]")!;
  button.onclick = async () => {
    try {
      await navigator.clipboard.writeText(field.value);
      status.textContent = "Copied.";
    } catch {
      field.focus();
      field.select();
      status.textContent = "Selected. Copy the text to your clipboard.";
    }
  };
}
