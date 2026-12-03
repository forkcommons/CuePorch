const token = location.hash.slice(1);
history.replaceState(null, "", location.pathname);
const form = document.querySelector("#join");
const field = document.querySelector("#joinName");
const message = document.querySelector("#joinMessage");
const done = document.querySelector("#joinDone");
const organization = document.querySelector("#joinOrganization");
const button = form.querySelector("button");
if (!token) {
    form.hidden = true;
    message.textContent = "Open the invitation link again.";
}
form.onsubmit = async (event) => {
    event.preventDefault();
    const name = field.value.trim();
    if (!name) {
        message.textContent = "Enter your name.";
        return;
    }
    button.disabled = true;
    message.textContent = "Joining…";
    try {
        const response = await fetch("/api/organization/join", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ token, name }),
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
        message.textContent = "Could not accept the invitation. Check your connection and try again.";
    }
    finally {
        button.disabled = false;
    }
};
export {};
