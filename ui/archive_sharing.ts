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
const dialog = document.querySelector<HTMLDialogElement>("[data-share-dialog]");
const opener = document.querySelector<HTMLButtonElement>("[data-share-open]");
if (dialog && opener) {
  const close = () => {
    if (typeof dialog.close === "function") dialog.close();
    else dialog.removeAttribute("open");
  };
  opener.addEventListener("click", () => {
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
  });
  for (const button of dialog.querySelectorAll<HTMLElement>("[data-share-close]")) {
    button.addEventListener("click", close);
  }
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) close();
  });
  dialog.addEventListener("close", () => opener.focus());
}
