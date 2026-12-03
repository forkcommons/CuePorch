import { viewerRequest } from "./audience_api.js";
import { teamRequest } from "./team_api.js";
const security = document.querySelector("#accountSecurity");
const status = document.querySelector("#authenticatorStatus");
const begin = document.querySelector("#authenticatorStart");
const confirmation = document.querySelector("#authenticatorConfirm");
const disable = document.querySelector("#authenticatorDisable");
const recovery = document.querySelector("#authenticatorRecovery");
const seed = document.querySelector("#authenticatorSeed");
const openApp = document.querySelector("#authenticatorOpen");
const emailSection = document.querySelector("#verifyAccountEmail");
const emailAddress = document.querySelector("#verifiedAccountAddress");
const emailStatus = document.querySelector("#verifyAccountEmailStatus");
const sendCode = document.querySelector("#sendVerificationCode");
const confirmEmail = document.querySelector("#confirmEmailCode");
const factorSection = document.querySelector("#emailFactor");
const factorStatus = document.querySelector("#emailFactorStatus");
const factorEnable = document.querySelector("#emailFactorEnable");
const factorDisable = document.querySelector("#emailFactorDisable");
const weeklySection = document.querySelector("#weekly-analytics");
const weeklyForm = document.querySelector("#weeklyAnalyticsPreference");
const weeklyStatus = document.querySelector("#weeklyAnalyticsStatus");
const noticeSection = document.querySelector("#notification-email");
const noticeForm = document.querySelector("#notificationEmailPreferences");
const noticeStatus = document.querySelector("#notificationEmailStatus");
const noticeSwitches = [...noticeForm.querySelectorAll("input[type=checkbox]")];
let savedNotices;
let setupTicket = "";
let emailTicket = "";
let appEnabled = false;
let busy = false;
async function request(method, body = {}, path = "authenticator") {
    const send = security.dataset.scope === "team" ? teamRequest : viewerRequest;
    const response = await send(path, method, body);
    if (response.ok)
        return response.json();
    const detail = new DOMParser().parseFromString(await response.text(), "text/html").querySelector("p")?.textContent;
    if (method === "GET" && response.status === 401)
        throw new Error("Sign in to manage your account security.");
    throw new Error(detail || "CuePorch could not complete the security request.");
}
async function perform(action, feedback = status) {
    if (busy)
        return;
    busy = true;
    sendCode.disabled = true;
    security.setAttribute("aria-busy", "true");
    try {
        await action();
    }
    catch (error) {
        feedback.textContent = error instanceof Error ? error.message : String(error);
    }
    finally {
        busy = false;
        security.removeAttribute("aria-busy");
        sendCode.disabled = false;
    }
}
function disposeSetup() {
    setupTicket = "";
    confirmation.reset();
    seed.value = "";
    openApp.removeAttribute("href");
    confirmation.hidden = true;
}
function state(enabled) {
    appEnabled = enabled;
    disposeSetup();
    begin.hidden = enabled;
    disable.hidden = !enabled;
    status.textContent = enabled ? "Authenticator sign-in is on." : "Authenticator sign-in is off.";
}
function bind(form, action, feedback = status) {
    form.addEventListener("submit", event => {
        event.preventDefault();
        const values = Object.fromEntries(new FormData(form));
        form.reset();
        void perform(() => action(values), feedback);
    });
}
bind(begin, async (values) => {
    const prepared = await request("POST", values);
    setupTicket = prepared.setup_ticket;
    seed.value = prepared.setup_key;
    openApp.href = prepared.app_link;
    begin.hidden = true;
    confirmation.hidden = false;
    status.textContent = "Enter a code from the app to confirm setup.";
    seed.focus();
});
bind(confirmation, async (values) => {
    const enabled = await request("PUT", { ...values, setup_ticket: setupTicket });
    state(true);
    showRecoveryCodes(enabled.recovery_codes);
    await readEmailFactor();
});
function showRecoveryCodes(codes = []) {
    const list = recovery.querySelector("ul");
    list.replaceChildren(...codes.map(code => {
        const item = document.createElement("li");
        item.textContent = code;
        return item;
    }));
    recovery.hidden = codes.length === 0;
}
bind(disable, async (values) => {
    await request("DELETE", values);
    showRecoveryCodes();
    state(false);
    await readEmailFactor();
});
document.querySelector("#authenticatorCancel").onclick = () => {
    if (!busy)
        state(false);
};
function emailState(address, message, canSend, canConfirm) {
    emailAddress.textContent = address;
    emailStatus.textContent = message;
    sendCode.hidden = !canSend;
    confirmEmail.hidden = !canConfirm;
    emailSection.hidden = false;
}
sendCode.onclick = () => void perform(async () => {
    const result = await request("POST", {}, "email-verification");
    if (result.verified)
        emailState(result.address, "Email verified.", false, false);
    else {
        emailState(result.address, "The relay accepted your code. Check your email.", true, true);
        confirmEmail.querySelector("input").focus();
    }
}, emailStatus);
bind(confirmEmail, async (values) => {
    const result = await request("PUT", values, "email-verification");
    emailState(result.address, "Email verified.", false, false);
    await readEmailFactor();
    await readWeeklyAnalytics();
    await readNotificationEmail();
}, emailStatus);
function showWeeklyAnalytics(result) {
    weeklySection.hidden = !result.eligible && !result.enabled;
    weeklyForm.elements.namedItem("enabled").checked = result.enabled;
    const available = result.eligible && result.verified && result.available;
    weeklyForm.querySelector("button").disabled = !result.enabled && !available;
    weeklyStatus.textContent = !result.eligible ? "This account does not have workspace report access."
        : !result.available ? "Email delivery is unavailable on this installation."
            : !result.verified ? "Verify your email to receive weekly analytics."
                : result.enabled ? "Weekly analytics email is on." : "Weekly analytics email is off.";
}
async function readWeeklyAnalytics() {
    if (weeklySection)
        showWeeklyAnalytics(await request("GET", {}, "weekly-analytics"));
}
weeklyForm?.addEventListener("submit", event => {
    event.preventDefault();
    const enabled = weeklyForm.elements.namedItem("enabled").checked;
    void perform(async () => showWeeklyAnalytics(await request("PUT", { enabled }, "weekly-analytics")), weeklyStatus);
});
function showNotificationEmail(result, message) {
    savedNotices = result;
    for (const field of noticeSwitches) {
        const { eligible, enabled } = result.preferences[field.name];
        field.checked = enabled;
        field.closest("label").hidden = !eligible && !enabled;
        field.disabled = !enabled && (!eligible || !result.available || !result.verified);
    }
    noticeForm.querySelector("button").disabled = noticeSwitches.every(field => field.disabled);
    noticeStatus.textContent = message ?? (!result.available ? "Email delivery is unavailable on this installation."
        : !result.verified ? "Verify your email to receive notifications."
            : "Choose what you want to receive at your verified email address.");
    noticeSection.hidden = false;
}
async function readNotificationEmail() {
    showNotificationEmail(await request("GET", {}, "notification-email"));
}
noticeForm.onsubmit = event => {
    event.preventDefault();
    const enabled = Object.fromEntries(noticeSwitches.filter(field => !field.disabled &&
        savedNotices.preferences[field.name].enabled !== field.checked).map(field => [field.name, field.checked]));
    void perform(async () => {
        showNotificationEmail(await request("PUT", { enabled }, "notification-email"), "Notification preferences saved.");
    }, noticeStatus);
};
async function readEmailFactor() {
    const factor = await request("GET", {}, "email-factor");
    emailTicket = "";
    begin.hidden = appEnabled || factor.enabled;
    factorEnable.hidden = factor.enabled || !factor.available || !factor.verified;
    const fallbackProof = document.getElementById("emailFallbackProof");
    fallbackProof.hidden = !appEnabled;
    fallbackProof.querySelector("input").required = appEnabled;
    factorDisable.hidden = !factor.enabled;
    factorStatus.textContent = factor.enabled ? "Email sign-in codes are on."
        : appEnabled && factor.available && factor.verified ? "Add verified email as a fallback while keeping your authenticator app."
            : !factor.available ? "Email sign-in codes are unavailable on this installation."
                : !factor.verified ? "Verify your email to use email sign-in codes." : "Email sign-in codes are off.";
    factorSection.hidden = false;
}
bind(factorEnable, async (values) => {
    const result = await request("PUT", values, "email-factor");
    showRecoveryCodes(result.recovery_codes);
    await readEmailFactor();
}, factorStatus);
bind(factorDisable, async (values) => {
    await request("DELETE", { ...values, email_ticket: emailTicket }, "email-factor");
    showRecoveryCodes();
    await readEmailFactor();
}, factorStatus);
document.querySelector("#emailFactorSend").onclick = () => void perform(async () => {
    const password = factorDisable.elements.namedItem("password");
    if (!password.reportValidity())
        return;
    const result = await request("POST", { password: password.value }, "email-factor/code");
    if (result.email_ticket)
        emailTicket = result.email_ticket;
    factorStatus.textContent = result.sent ? "Check your email for the security code."
        : "Use the last code you received, wait before sending another, or enter an unused recovery code.";
    factorDisable.elements.namedItem("code").focus();
}, factorStatus);
void perform(async () => {
    state((await request("GET")).enabled);
    const result = await request("GET", {}, "email-verification");
    const message = result.verified ? "Email verified." : result.pending ? "Enter the verification code from your email."
        : result.available ? "Email is awaiting verification." : "Email delivery is unavailable on this installation.";
    emailState(result.address, message, !result.verified && result.available, result.pending);
    await readEmailFactor();
    await readWeeklyAnalytics();
    await readNotificationEmail();
});
