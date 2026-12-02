import { sessionMarker, teamRequest } from "./team_api.js";
const navigation = document.querySelector(".operator-navigation");
if (navigation) {
    try {
        const preference = "cueporchWorkspaceNavigation";
        navigation.open = localStorage.getItem(preference) !== "collapsed";
        const savePreference = () => localStorage.setItem(preference, navigation.open ? "expanded" : "collapsed");
        navigation.addEventListener("toggle", savePreference);
        // A navigation can unload the document before the queued toggle event fires.
        window.addEventListener("pagehide", savePreference);
    }
    catch {
        // The native disclosure still works when storage is blocked.
    }
}
export function showWorkspaceSwitcher(workspaces) {
    const linked = navigation?.querySelector("#linkedWorkspaces");
    if (!linked)
        return;
    linked.querySelector("ul").replaceChildren(...workspaces.map(workspace => {
        const item = document.createElement("li");
        const link = document.createElement("a");
        link.href = new URL("/team", workspace.origin).href;
        link.rel = "noreferrer";
        link.textContent = workspace.name;
        item.append(link);
        return item;
    }));
    linked.hidden = workspaces.length === 0;
}
export function showTeamNavigation(member, operator = false, identity = false) {
    const owner = member?.role === "owner";
    const access = {
        manager: operator || owner || member?.role === "admin",
        creator: Boolean(member && member.role !== "viewer"),
        owner: operator || owner,
        identity: identity || owner,
    };
    for (const link of document.querySelectorAll("[data-team-navigation] a[data-access]")) {
        link.hidden = !access[link.dataset.access];
    }
    if (member?.workspaces || !member)
        showWorkspaceSwitcher(member?.workspaces ?? []);
}
export async function refreshTeamNavigation() {
    const result = await teamRequest("account");
    if (result.ok) {
        showTeamNavigation(await result.json());
        return;
    }
    const credential = sessionStorage.getItem("cueporchOperator");
    if (credential && credential !== sessionMarker && (await teamRequest("settings", "GET", {}, credential)).ok) {
        showTeamNavigation(undefined, true);
        const response = await fetch("/api/team/identity", {
            method: "HEAD", headers: { Authorization: `Bearer ${credential}` },
        });
        if (response.ok)
            showTeamNavigation(undefined, true, true);
    }
}
const team = navigation?.querySelector("[data-team-navigation]");
if (team && !team.closest("#teamLibrary"))
    void refreshTeamNavigation().catch(() => { });
