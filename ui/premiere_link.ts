import {checked, sessionMarker} from "./team_api.js";

const form = document.querySelector<HTMLFormElement>("#premiereLink")!;
const operator = document.querySelector<HTMLInputElement>("#premiereOperator")!;
const replace = document.querySelector<HTMLInputElement>("#premiereReplace")!;
const code = document.querySelector<HTMLInputElement>("#premiereCode")!;
const row = document.querySelector<HTMLElement>("#premiereCodeRow")!;
const notice = document.querySelector<HTMLElement>("#premiereNotice")!;
const revoke = document.querySelector<HTMLButtonElement>("#premiereRevoke")!;
document.querySelector<HTMLOutputElement>("#premiereWorkspace")!.textContent = location.origin;

async function change(method: "POST" | "DELETE") {
  const credential = operator.value.trim() || sessionStorage.getItem("cueporchOperator") || sessionMarker;
  operator.value = "";
  const controls = Array.from(form.querySelectorAll("button"));
  for (const button of controls) button.disabled = true;
  row.hidden = true;
  code.value = "";
  notice.textContent = "";
  try {
    const response = await checked(await fetch("/api/operator/premiere/link", {
      method, cache: "no-store",
      headers: {Authorization: "Bearer " + credential, "X-CuePorch-Team": "1", "Content-Type": "application/json"},
      body: method === "POST" ? JSON.stringify({replace: replace.checked}) : undefined,
    }));
    if (method === "POST") {
      code.value = (await response.json()).token;
      row.hidden = false;
      code.select();
      notice.textContent = "Premiere link code created. It expires in 30 minutes.";
    } else {
      notice.textContent = "Premiere link revoked.";
    }
  } catch (error) {
    notice.textContent = error instanceof Error ? error.message : "Unable to update the link.";
  } finally {
    for (const button of controls) button.disabled = false;
  }
}

form.addEventListener("submit", event => {
  event.preventDefault();
  void change("POST");
});
revoke.addEventListener("click", () => void change("DELETE"));
