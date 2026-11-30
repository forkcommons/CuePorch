import { checked, sessionMarker } from "./team_api.js";
const page = document.querySelector("main");
const access = document.querySelector("#protectedAccess");
const credential = access?.querySelector("input");
const controls = document.querySelector("#protectedControls");
const status = document.querySelector("#protectedStatus");
const buttons = Array.from(controls.querySelectorAll("[data-action]"));
const messages = {
    off: "Protection is off.",
    queued: "A protected generation is queued.",
    rendering: "Preparing a protected generation.",
    ready: "Protected playback is ready.",
    handoff: "Waiting for the old delivery to become private.",
    blocked: "Protected playback cannot activate.",
    failed: "The latest generation failed.",
    withdrawn: "Playback is withdrawn. Clear links are still blocked.",
};
let busy = false;
async function show(action) {
    if (busy)
        return;
    busy = true;
    try {
        const authorization = page.dataset.team ? sessionMarker : credential?.value;
        const response = await checked(await fetch(`/api/library/work/${page.dataset.work}/protected-playback`, {
            method: action ? "PUT" : "GET",
            headers: { "Authorization": `Bearer ${authorization}`, "X-CuePorch-Team": "1", "Content-Type": "application/json" },
            body: action ? JSON.stringify({ action }) : undefined,
        }));
        const { state, ready, issue } = await response.json();
        const priorActive = ready && ["queued", "rendering", "failed"].includes(state);
        status.textContent = [messages[state], priorActive ? "The previous protected generation remains active." : "", issue]
            .filter(Boolean).join(" ");
        const pending = ["queued", "rendering", "handoff"].includes(state);
        for (const button of buttons) {
            button.hidden = button.dataset.action === "enable" ? ready : button.dataset.action === "rotate" ? !ready : state === "off";
            button.disabled = pending && button.dataset.action !== "withdraw";
        }
        controls.hidden = false;
        if (access)
            access.hidden = true;
        if (credential)
            sessionStorage.setItem("cueporchOperator", credential.value);
    }
    catch (error) {
        status.textContent = error instanceof Error ? error.message : "Protected playback is unavailable.";
    }
    finally {
        busy = false;
    }
}
if (access && credential) {
    credential.value = sessionStorage.getItem("cueporchOperator") || "";
    access.onsubmit = event => { event.preventDefault(); void show(); };
}
for (const button of buttons)
    button.onclick = () => void show(button.dataset.action);
document.querySelector("#protectedRefresh").onclick = () => void show();
if (page.dataset.team || credential?.value)
    void show();
