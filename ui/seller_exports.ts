import {activeOperatorCredential, checked, operatorAuthHeaders} from "./team_api.js";

interface Report {kind: string; digest: string; label: string; rows: number}
const key = document.querySelector<HTMLInputElement>("#key")!;
const form = document.querySelector<HTMLFormElement>("#sellerForm")!;
const reports = document.querySelector<HTMLUListElement>("#sellerReports")!;
const status = document.querySelector<HTMLElement>("#sellerStatus")!;
const path = "/api/migration/seller-exports";
const auth = (method = "GET") => operatorAuthHeaders(activeOperatorCredential(key), {}, method);

async function refresh() {
  reports.replaceChildren();
  const response = await checked(await fetch(path, {credentials: "same-origin", headers: auth()}));
  const {exports}: {exports: Report[]} = await response.json();
  for (const report of exports) {
    const item = document.createElement("li");
    const download = document.createElement("button");
    download.type = "button";
    download.textContent = "Download CSV";
    download.onclick = () => perform(async () => {
      const response = await checked(await fetch(path + "/" + report.kind + "/" + report.digest, {credentials: "same-origin", headers: auth()}));
      const url = URL.createObjectURL(await response.blob());
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = report.kind + "-" + report.digest + ".csv";
      anchor.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    });
    item.append(report.label + " · " + report.kind + " · " + report.rows + " rows ", download);
    reports.append(item);
  }
  status.textContent = exports.length ? "" : "No seller reports saved.";
}

function perform(action: () => Promise<void>) {
  status.textContent = "";
  void action().catch(error => {status.textContent = error instanceof Error ? error.message : String(error);});
}
document.querySelector<HTMLButtonElement>("#sellerRefresh")!.onclick = () => perform(refresh);
form.onsubmit = event => {
  event.preventDefault();
  perform(async () => {
    const response = await checked(await fetch(path, {method: "POST", credentials: "same-origin", headers: auth("POST"), body: new FormData(form)}));
    const duplicate = response.status === 200;
    form.reset();
    await refresh();
    status.textContent = duplicate ? "This report was already saved." : "Private report saved.";
  });
};

document.getElementById("sellerClosure")!.onclick = () => perform(async () => {
  const response = await checked(await fetch(path + "/closure.json", {credentials: "same-origin", headers: auth()}));
  const url = URL.createObjectURL(await response.blob());
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = "cueporch-vod-closure.json";
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});
