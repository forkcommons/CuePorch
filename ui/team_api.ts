export const sessionMarker = "team-session";
export const roleLabels = {
  owner: "Owner", admin: "Administrator", contributor_plus: "Contributor Plus", contributor: "Contributor", viewer: "Viewer",
};
export type Role = keyof typeof roleLabels;

export interface WorkspaceLink {name: string; origin: string}
export interface Member {id: string; name: string; email: string; role: Role; workspaces?: WorkspaceLink[]}

export function hasManagerSession(): boolean {
  return document.body?.dataset.teamManager === "true";
}

export function activeOperatorCredential(input?: HTMLInputElement | null): string {
  const value = input?.value || "";
  if (value) return value;
  return hasManagerSession() ? sessionMarker : "";
}

export function persistOperatorCredential(credential: string): void {
  if (credential && credential !== sessionMarker) {
    sessionStorage.setItem("cueporchOperator", credential);
  }
}

export function operatorAuthHeaders(
  credential: string,
  extra: Record<string, string> = {},
  method = "GET",
): Record<string, string> {
  const headers: Record<string, string> = {...extra};
  if (credential) headers.Authorization = `Bearer ${credential}`;
  if (credential === sessionMarker && method !== "GET" && method !== "HEAD") {
    headers["X-CuePorch-Team"] = "1";
  }
  return headers;
}

export async function teamRequest(path: string, method = "GET", body: object = {}, credential = "") {
  const headers: Record<string, string> = {};
  if (credential) headers.Authorization = `Bearer ${credential}`;
  if (method !== "GET") {
    headers["Content-Type"] = "application/json";
    headers["X-CuePorch-Team"] = "1";
  }
  return fetch(`/api/team/${path}`, {method, headers, credentials: "same-origin", body: method === "GET" ? undefined : JSON.stringify(body)});
}

export async function checked(response: Response) {
  if (response.ok) return response;
  const page = new DOMParser().parseFromString(await response.text(), "text/html");
  throw new Error(page.querySelector("p")?.textContent || `Team request failed (${response.status}).`);
}
