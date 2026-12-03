type Member = {
  organization: {name: string};
  member: {
    id: string;
    name: string;
    login: string;
    role: string;
    state: string;
    joined: number;
  };
};

const form = document.querySelector<HTMLFormElement>("#organizationSignIn")!;
const login = document.querySelector<HTMLInputElement>("#organizationLogin")!;
const password = document.querySelector<HTMLInputElement>("#organizationPassword")!;
const message = document.querySelector<HTMLParagraphElement>("#organizationMessage")!;
const view = document.querySelector<HTMLElement>("#organizationMemberView")!;
const name = document.querySelector<HTMLElement>("#organizationMemberName")!;
const organization = document.querySelector<HTMLElement>("#organizationMemberOrganization")!;
const memberLogin = document.querySelector<HTMLElement>("#organizationMemberLogin")!;
const role = document.querySelector<HTMLElement>("#organizationMemberRole")!;
const state = document.querySelector<HTMLElement>("#organizationMemberState")!;
const joined = document.querySelector<HTMLElement>("#organizationMemberJoined")!;
const signOut = document.querySelector<HTMLButtonElement>("#organizationSignOut")!;
const button = form.querySelector("button")!;

const mutationHeaders = {"X-CuePorch-Organization": "1"};

function show(data: Member) {
  form.hidden = true;
  message.textContent = "";
  name.textContent = data.member.name;
  organization.textContent = data.organization.name;
  memberLogin.textContent = data.member.login;
  role.textContent = data.member.role;
  state.textContent = data.member.state;
  joined.textContent = data.member.joined
    ? new Date(data.member.joined * 1000).toLocaleDateString()
    : "";
  view.hidden = false;
  password.value = "";
}

function signedOut(text = "") {
  view.hidden = true;
  form.hidden = false;
  password.value = "";
  message.textContent = text;
}

async function current() {
  const response = await fetch("/api/organization/me", {cache: "no-store"});
  if (response.ok) {
    show(await response.json() as Member);
  } else {
    signedOut(response.status === 401 ? "" : "Organization sign-in is unavailable right now.");
  }
}

form.onsubmit = async event => {
  event.preventDefault();
  const signInName = login.value.trim().toLowerCase();
  if (!signInName || !password.value) {
    message.textContent = "Enter your sign-in name and password.";
    return;
  }
  button.disabled = true;
  message.textContent = "Signing in…";
  try {
    const response = await fetch("/api/organization/session", {
      method: "POST",
      headers: {"Content-Type": "application/json", ...mutationHeaders},
      body: JSON.stringify({login: signInName, password: password.value}),
    });
    if (response.status === 429) {
      message.textContent = "Too many attempts. Wait a few minutes and try again.";
      return;
    }
    if (response.status === 401) {
      message.textContent = "That sign-in name or password did not match an active organization member.";
      return;
    }
    if (!response.ok) {
      message.textContent = "Could not sign in to the organization.";
      return;
    }
    show(await response.json() as Member);
  } catch {
    message.textContent = "Could not sign in to the organization. Check your connection and try again.";
  } finally {
    button.disabled = false;
  }
};

signOut.onclick = async () => {
  signOut.disabled = true;
  try {
    const response = await fetch("/api/organization/session", {
      method: "DELETE",
      headers: mutationHeaders,
    });
    if (!response.ok && response.status !== 401) {
      message.textContent = "Could not sign out. Try again.";
      return;
    }
    signedOut("Signed out of the organization.");
  } catch {
    message.textContent = "Could not sign out. Check your connection and try again.";
  } finally {
    signOut.disabled = false;
  }
};

void current();
