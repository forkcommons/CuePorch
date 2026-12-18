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
