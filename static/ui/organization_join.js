const token = location.hash.slice(1);
const setup = new URLSearchParams(location.search).get("setup") === "1";
history.replaceState(null, "", location.pathname + (setup ? "?setup=1" : ""));
const form = document.querySelector("#join");
const nameLabel = document.querySelector("#joinNameLabel");
const field = document.querySelector("#joinName");
const login = document.querySelector("#joinLogin");
const password = document.querySelector("#joinPassword");
const confirm = document.querySelector("#joinConfirm");
const message = document.querySelector("#joinMessage");
const done = document.querySelector("#joinDone");
const organization = document.querySelector("#joinOrganization");
const button = form.querySelector("button");
if (setup) {
    nameLabel.hidden = true;
    button.textContent = "Save organization sign-in";
}
if (!token) {
    form.hidden = true;
    message.textContent = "Open the invitation link again.";
}
form.onsubmit = async (event) => {
    event.preventDefault();
    const name = field.value.trim();
    const signInName = login.value.trim().toLowerCase();
    if (!setup && !name) {
        message.textContent = "Enter your name.";
        return;
    }
    if (signInName.length < 3) {
        message.textContent = "Use at least 3 characters for the sign-in name.";
        return;
    }
    if (password.value.length < 12) {
        message.textContent = "Use a password of 12 to 256 characters.";
        return;
    }
    if (password.value !== confirm.value) {
        message.textContent = "The passwords do not match.";
        return;
    }
    button.disabled = true;
    message.textContent = "Saving…";
    try {
        const response = await fetch("/api/organization/join", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                token,
                name: setup ? "" : name,
                login: signInName,
                password: password.value,
            }),
        });
        if (!response.ok) {
            const text = new DOMParser().parseFromString(await response.text(), "text/html")
                .querySelector("p")?.textContent;
            message.textContent = text || "This invitation is no longer available. Ask the organization owner for a new one.";
            return;
        }
        const data = await response.json();
        form.hidden = true;
        message.textContent = "";
        organization.textContent = data.organization;
        done.hidden = false;
    }
    catch {
        message.textContent = "Could not save the organization sign-in. Check your connection and try again.";
    }
    finally {
        button.disabled = false;
    }
};
export {};
