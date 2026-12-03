const video = document.querySelector("video");
const button = document.querySelector("[data-remote-playback]");
const status = document.querySelector("[data-remote-status]");
let available = false;
let state = "disconnected";
let picker;
let selecting = false;
function update() {
    if (!button)
        return;
    button.hidden = !available && state === "disconnected";
    button.disabled = button.hidden || selecting;
    button.setAttribute("aria-pressed", String(state !== "disconnected"));
}
function setAvailable(value) {
    if (available === value)
        return;
    available = value;
    update();
    video.dispatchEvent(new CustomEvent("remoteplaybackavailabilitychange", { detail: available }));
}
function setState(value) {
    if (state === value)
        return;
    state = value;
    update();
    const event = state === "connecting" ? "connecting" : state === "connected" ? "connect" : "disconnect";
    video.dispatchEvent(new Event("remoteplayback" + event));
}
export const archiveRemotePlayback = {
    availability: () => available ? "available" : "unavailable",
    state: () => state,
    async prompt() {
        if (!picker || video.disableRemotePlayback || (!available && state === "disconnected")) {
            throw new DOMException("No playback device is available.", "NotFoundError");
        }
        if (!navigator.userActivation?.isActive) {
            throw new DOMException("Use a viewer click inside the video player.", "NotAllowedError");
        }
        if (selecting)
            throw new DOMException("The device picker is already open.", "InvalidStateError");
        selecting = true;
        status.textContent = "";
        update();
        try {
            await picker();
        }
        catch (error) {
            if (error instanceof DOMException && error.name === "NotFoundError")
                setAvailable(false);
            throw error;
        }
        finally {
            selecting = false;
            update();
        }
    },
};
function devicePicker(open) {
    if (!button)
        return;
    picker = open;
    button.onclick = async () => {
        if (button.disabled || video.disableRemotePlayback)
            return;
        try {
            await archiveRemotePlayback.prompt();
        }
        catch (error) {
            const name = error instanceof Error || error instanceof DOMException ? error.name : "";
            if (name === "NotFoundError") {
                status.textContent = "No playback device is available.";
            }
            else if (name !== "NotAllowedError" && name !== "AbortError") {
                status.textContent = "Could not open the playback device picker.";
            }
        }
    };
}
function setup() {
    if (!button || video.disableRemotePlayback)
        return;
    const airPlay = video.webkitShowPlaybackTargetPicker;
    if (typeof airPlay === "function") {
        if (button.dataset.airplay !== "yes") {
            video.disableRemotePlayback = true;
            return;
        }
        button.textContent = "AirPlay";
        const updateWireless = () => {
            setState(video.webkitCurrentPlaybackTargetIsWireless ? "connected" : "disconnected");
        };
        video.addEventListener("webkitplaybacktargetavailabilitychanged", event => {
            setAvailable(event.availability === "available");
        });
        video.addEventListener("webkitcurrentplaybacktargetiswirelesschanged", updateWireless);
        updateWireless();
        devicePicker(() => airPlay.call(video));
        return;
    }
    if (button.dataset.cast !== "yes") {
        video.disableRemotePlayback = true;
        return;
    }
    const remote = video.remote;
    if (typeof remote?.watchAvailability !== "function" || typeof remote.prompt !== "function")
        return;
    const updateConnection = () => setState(remote.state);
    for (const event of ["connecting", "connect", "disconnect"])
        remote.addEventListener(event, updateConnection);
    updateConnection();
    devicePicker(() => remote.prompt());
    void remote.watchAvailability(setAvailable).then(id => {
        window.addEventListener("pagehide", event => {
            if (!event.persisted)
                void remote.cancelWatchAvailability(id).catch(() => { });
        });
    }).catch(() => { });
}
setup();
