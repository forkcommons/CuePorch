const token = location.hash.slice(1);
const params = new URLSearchParams(location.search);
const setup = params.get("setup") === "1";
const reset = setup && params.get("reset") === "1";
const remote = document.documentElement.dataset.remote === "1";
const scope = remote ? "organization sign-in" : "local organization sign-in";
history.replaceState(
  null,
  "",
  location.pathname + (setup ? "?setup=1" + (reset ? "&reset=1" : "") : ""),
);
const form = document.querySelector<HTMLFormElement>("#join")!;
const heading = document.querySelector<HTMLElement>("#joinHeading")!;
const intro = document.querySelector<HTMLElement>("#joinIntro")!;
const nameLabel = document.querySelector<HTMLLabelElement>("#joinNameLabel")!;
const field = document.querySelector<HTMLInputElement>("#joinName")!;
const login = document.querySelector<HTMLInputElement>("#joinLogin")!;
const password = document.querySelector<HTMLInputElement>("#joinPassword")!;
const confirm = document.querySelector<HTMLInputElement>("#joinConfirm")!;
const message = document.querySelector<HTMLParagraphElement>("#joinMessage")!;
const done = document.querySelector<HTMLElement>("#joinDone")!;
const doneText = document.querySelector<HTMLElement>("#joinDoneText")!;
const organization = document.querySelector<HTMLElement>("#joinOrganization")!;
const button = form.querySelector("button")!;

if (reset) {
  document.title = "Reset organization sign-in · CuePorch";
  heading.textContent = "Reset organization sign-in";
  intro.textContent = `This single-use link resets the ${scope} for one active member. Saving a new password ends every organization session for this member. It does not change a workspace account, role, session, link or file.`;
  nameLabel.hidden = true;
  button.textContent = "Save new organization sign-in";
  doneText.textContent = `Your ${scope} was reset. Every previous organization session for this member was ended.`;
} else if (setup) {
  document.title = "Set up organization sign-in · CuePorch";
  heading.textContent = "Set up organization sign-in";
  intro.textContent = `This single-use link sets up the ${scope} for one active member. It does not create or change a workspace account, role, session, link or file.`;
  nameLabel.hidden = true;
  button.textContent = "Save organization sign-in";
}

if (!token) {
  form.hidden = true;
  message.textContent = "Open the invitation link again.";
}

form.onsubmit = async event => {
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
      headers: {"Content-Type": "application/json"},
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
    const data: {organization: string} = await response.json();
    form.hidden = true;
    message.textContent = "";
    organization.textContent = data.organization;
    done.hidden = false;
  } catch {
    message.textContent = "Could not save the organization sign-in. Check your connection and try again.";
  } finally {
    button.disabled = false;
  }
};
