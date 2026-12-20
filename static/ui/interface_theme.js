const preferenceKey = "cueporch.interface-theme";
const root = document.documentElement;
const controls = document.querySelectorAll("[data-interface-theme-toggle]");
const systemMedia = typeof window.matchMedia === "function"
    ? window.matchMedia("(prefers-color-scheme: dark)")
    : null;
function resolveDark(saved) {
    if (saved === "dark")
        return true;
    if (saved === "light")
        return false;
    return Boolean(systemMedia?.matches);
}
function readSaved() {
    try {
        return localStorage.getItem(preferenceKey);
    }
    catch {
        return null;
    }
}
function applyTheme(dark) {
    root.dataset.interfaceTheme = dark ? "dark" : "light";
    for (const control of controls) {
        control.setAttribute("aria-pressed", String(dark));
        const darkLabel = control.dataset.labelDark || "Dark mode";
        const lightLabel = control.dataset.labelLight || "Light mode";
        control.textContent = dark ? lightLabel : darkLabel;
    }
}
applyTheme(resolveDark(readSaved()));
for (const control of controls) {
    control.hidden = false;
    control.addEventListener("click", () => {
        const dark = root.dataset.interfaceTheme !== "dark";
        applyTheme(dark);
        try {
            localStorage.setItem(preferenceKey, dark ? "dark" : "light");
        }
        catch {
            // Keep the applied theme when the browser blocks storage.
        }
    });
}
window.addEventListener("storage", (event) => {
    if (event.storageArea === localStorage && (event.key === preferenceKey || event.key === null)) {
        applyTheme(resolveDark(event.newValue));
    }
});
systemMedia?.addEventListener("change", () => {
    if (readSaved() === null)
        applyTheme(systemMedia.matches);
});
export {};
