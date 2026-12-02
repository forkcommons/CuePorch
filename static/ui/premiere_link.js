import { checked, sessionMarker } from "./team_api.js";
const form = document.querySelector("#premiereLink");
const operator = document.querySelector("#premiereOperator");
const replace = document.querySelector("#premiereReplace");
const code = document.querySelector("#premiereCode");
const row = document.querySelector("#premiereCodeRow");
const notice = document.querySelector("#premiereNotice");
const revoke = document.querySelector("#premiereRevoke");
document.querySelector("#premiereWorkspace").textContent = location.origin;
async function change(method) {
    const credential = operator.value.trim() || sessionStorage.getItem("cueporchOperator") || sessionMarker;
    operator.value = "";
    const controls = Array.from(form.querySelectorAll("button"));
    for (const button of controls)
        button.disabled = true;
    row.hidden = true;
    code.value = "";
    notice.textContent = "";
    try {
        const response = await checked(await fetch("/api/operator/premiere/link", {
            method, cache: "no-store",
            headers: { Authorization: "Bearer " + credential, "X-CuePorch-Team": "1", "Content-Type": "application/json" },
            body: method === "POST" ? JSON.stringify({ replace: replace.checked }) : undefined,
        }));
        if (method === "POST") {
            code.value = (await response.json()).token;
            row.hidden = false;
            code.select();
            notice.textContent = "Premiere link code created. It expires in 30 minutes.";
        }
        else {
            notice.textContent = "Premiere link revoked.";
        }
    }
    catch (error) {
        notice.textContent = error instanceof Error ? error.message : "Unable to update the link.";
    }
    finally {
        for (const button of controls)
            button.disabled = false;
    }
}
form.addEventListener("submit", event => {
    event.preventDefault();
    void change("POST");
});
revoke.addEventListener("click", () => void change("DELETE"));
