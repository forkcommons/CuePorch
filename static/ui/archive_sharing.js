for (const panel of document.querySelectorAll("[data-archive-copy]")) {
    const field = panel.querySelector("input, textarea");
    const button = panel.querySelector("button");
    const status = panel.querySelector("[role=status]");
    button.onclick = async () => {
        try {
            await navigator.clipboard.writeText(field.value);
            status.textContent = "Copied.";
        }
        catch {
            field.focus();
            field.select();
            status.textContent = "Selected. Copy the text to your clipboard.";
        }
    };
}
const dialog = document.querySelector("[data-share-dialog]");
const opener = document.querySelector("[data-share-open]");
if (dialog && opener) {
    const focusable = () => Array.from(dialog.querySelectorAll('a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')).filter((element) => element.getClientRects().length > 0 && !element.hidden);
    const close = () => {
        if (typeof dialog.close === "function")
            dialog.close();
        else
            dialog.removeAttribute("open");
    };
    opener.addEventListener("click", () => {
        if (typeof dialog.showModal === "function")
            dialog.showModal();
        else
            dialog.setAttribute("open", "");
        const items = focusable();
        if (items.length && !dialog.contains(document.activeElement))
            items[0].focus();
    });
    dialog.addEventListener("keydown", (event) => {
        if (event.key !== "Tab")
            return;
        const items = focusable();
        if (!items.length)
            return;
        const first = items[0];
        const last = items[items.length - 1];
        if (event.shiftKey && (document.activeElement === first || !dialog.contains(document.activeElement))) {
            event.preventDefault();
            last.focus();
        }
        else if (!event.shiftKey && (document.activeElement === last || !dialog.contains(document.activeElement))) {
            event.preventDefault();
            first.focus();
        }
    });
    for (const button of dialog.querySelectorAll("[data-share-close]")) {
        button.addEventListener("click", close);
    }
    dialog.addEventListener("click", (event) => {
        if (event.target === dialog)
            close();
    });
    dialog.addEventListener("close", () => opener.focus());
}
export {};
