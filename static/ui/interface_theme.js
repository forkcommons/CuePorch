const preferenceKey = "cueporch.interface-theme";
const root = document.documentElement;
const controls = document.querySelectorAll("[data-interface-theme-toggle]");
function applyTheme(dark) {
    if (dark)
        root.dataset.interfaceTheme = "dark";
    else
        delete root.dataset.interfaceTheme;
    for (const control of controls) {
        control.setAttribute("aria-pressed", String(dark));
        const darkLabel = control.dataset.labelDark || "Dark mode";
        const lightLabel = control.dataset.labelLight || "Light mode";
        control.textContent = dark ? lightLabel : darkLabel;
    }
}
try {
    applyTheme(localStorage.getItem(preferenceKey) === "dark");
}
catch {
    // A browser without persistent storage still supports the current page's choice.
}
for (const control of controls) {
    control.hidden = false;
    control.addEventListener("click", () => {
        const dark = root.dataset.interfaceTheme !== "dark";
        applyTheme(dark);
        try {
            if (dark)
                localStorage.setItem(preferenceKey, "dark");
            else
                localStorage.removeItem(preferenceKey);
        }
        catch {
            // Keep the applied theme when the browser blocks storage.
        }
    });
}
window.addEventListener("storage", (event) => {
    if (event.storageArea === localStorage && (event.key === preferenceKey || event.key === null)) {
        applyTheme(event.newValue === "dark");
    }
});
export {};
