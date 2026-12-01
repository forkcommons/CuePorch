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
export {};
