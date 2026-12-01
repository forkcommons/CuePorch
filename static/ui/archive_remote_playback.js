const video = document.querySelector("video");
const button = document.querySelector("[data-remote-playback]");
const status = document.querySelector("[data-remote-status]");
let available = false;
let connected = false;
let selecting = false;
function update() {
    button.hidden = !available && !connected;
    button.disabled = button.hidden || selecting;
    button.setAttribute("aria-pressed", String(connected));
}
function devicePicker(open) {
    button.onclick = async () => {
        if (button.disabled || video.disableRemotePlayback)
            return;
        selecting = true;
        status.textContent = "";
        update();
        try {
            await open();
        }
        catch (error) {
            const name = error instanceof Error || error instanceof DOMException ? error.name : "";
            if (name === "NotFoundError") {
                available = false;
                status.textContent = "No playback device is available.";
            }
            else if (name !== "NotAllowedError" && name !== "AbortError") {
                status.textContent = "Could not open the playback device picker.";
            }
        }
        finally {
            selecting = false;
            update();
        }
    };
}
function setup() {
    if (video.disableRemotePlayback)
        return;
    const airPlay = video.webkitShowPlaybackTargetPicker;
    if (typeof airPlay === "function") {
        if (button.dataset.airplay !== "yes") {
            video.disableRemotePlayback = true;
            return;
        }
        button.textContent = "AirPlay";
        const updateWireless = () => {
            connected = Boolean(video.webkitCurrentPlaybackTargetIsWireless);
            update();
        };
        video.addEventListener("webkitplaybacktargetavailabilitychanged", event => {
            available = event.availability === "available";
            update();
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
    const updateConnection = () => {
        connected = remote.state !== "disconnected";
        update();
    };
    for (const event of ["connecting", "connect", "disconnect"])
        remote.addEventListener(event, updateConnection);
    updateConnection();
    devicePicker(() => remote.prompt());
    void remote.watchAvailability(value => {
        available = value;
        update();
    }).then(id => {
        window.addEventListener("pagehide", event => {
            if (!event.persisted)
                void remote.cancelWatchAvailability(id).catch(() => { });
        });
    }).catch(() => { });
}
setup();
export {};
