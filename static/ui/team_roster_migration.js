export function setupVimeoRoster(call, credential, reload) {
    const root = document.getElementById("vimeo-roster");
    if (!root)
        return;
    const fileInput = root.querySelector("#vimeo-roster-file");
    const workspaceField = root.querySelector("#vimeo-roster-workspace-field");
    const workspaceSelect = root.querySelector("#vimeo-roster-workspace");
    const compareBtn = root.querySelector("#vimeo-roster-compare");
    const applyBtn = root.querySelector("#vimeo-roster-apply");
    const emailCheckbox = root.querySelector("#vimeo-roster-email");
    const statusEl = root.querySelector("#vimeo-roster-status");
    const table = root.querySelector("#vimeo-roster-table");
    const rowsBody = root.querySelector("#vimeo-roster-rows");
    const keyInput = document.getElementById("teamManagementKey");
    if (!fileInput ||
        !workspaceField ||
        !workspaceSelect ||
        !compareBtn ||
        !applyBtn ||
        !statusEl ||
        !table ||
        !rowsBody) {
        return;
    }
    let rows = [];
    let epoch = 0;
    let busy = false;
    const setStatus = (message) => {
        statusEl.textContent = message;
    };
    const label = (value) => value.replace(/_/g, " ");
    const isCurrent = (myEpoch, cred) => myEpoch === epoch && cred === credential();
    const setControlsEnabled = (enabled) => {
        const hasFile = !!fileInput.files?.length;
        fileInput.disabled = !enabled;
        workspaceSelect.disabled = !enabled;
        if (emailCheckbox)
            emailCheckbox.disabled = !enabled;
        compareBtn.disabled = !enabled || !hasFile;
        applyBtn.disabled =
            !enabled ||
                !rows.some((r) => r.status === "invite" && r.invitation !== "success");
    };
    const clearRoster = () => {
        rows = [];
        rowsBody.textContent = "";
        table.hidden = true;
        applyBtn.disabled = true;
    };
    const updateInviteCell = (row) => {
        const cell = row.inviteCell;
        if (!cell)
            return;
        cell.textContent = "";
        if (row.status !== "invite")
            return;
        if (row.invitation === "success") {
            if (row.delivery === "accepted") {
                cell.textContent = "Email delivered";
            }
            else if (row.privateLink) {
                const input = document.createElement("input");
                input.type = "text";
                input.readOnly = true;
                input.value = row.privateLink;
                input.setAttribute("aria-label", `Private invitation link for ${row.email}`);
                cell.appendChild(input);
            }
            else {
                cell.textContent = "Invitation created";
            }
        }
        else if (row.invitation === "failed") {
            cell.textContent = "Failed — retry";
        }
    };
    const renderRows = () => {
        rowsBody.textContent = "";
        for (const row of rows) {
            const tr = document.createElement("tr");
            const emailCell = document.createElement("td");
            emailCell.textContent = row.email;
            tr.appendChild(emailCell);
            const nameCell = document.createElement("td");
            nameCell.textContent = row.name;
            tr.appendChild(nameCell);
            const roleCell = document.createElement("td");
            roleCell.textContent = row.role;
            tr.appendChild(roleCell);
            const statusCell = document.createElement("td");
            statusCell.textContent =
                label(row.status) + (row.reason ? ` — ${label(row.reason)}` : "");
            tr.appendChild(statusCell);
            const inviteCell = document.createElement("td");
            row.inviteCell = inviteCell;
            updateInviteCell(row);
            tr.appendChild(inviteCell);
            rowsBody.appendChild(tr);
        }
    };
    const handleCompare = async () => {
        if (busy)
            return;
        const file = fileInput.files?.[0];
        if (!file) {
            setStatus("Choose a CSV file first.");
            return;
        }
        const myEpoch = ++epoch;
        const cred = credential();
        const chosen = workspaceSelect.value;
        busy = true;
        setControlsEnabled(false);
        try {
            const csv = await file.text();
            if (!isCurrent(myEpoch, cred))
                return;
            const response = await call("vimeo-roster", "POST", {
                csv,
                workspace: workspaceSelect.value || "",
            });
            if (!isCurrent(myEpoch, cred))
                return;
            const data = (await response.json());
            if (!isCurrent(myEpoch, cred))
                return;
            if (chosen === "" && data.workspaces.length > 0) {
                workspaceSelect.replaceChildren(new Option("Choose a source workspace", ""));
                for (const name of data.workspaces) {
                    const option = document.createElement("option");
                    option.value = name;
                    option.textContent = name;
                    workspaceSelect.appendChild(option);
                }
                workspaceField.hidden = false;
                clearRoster();
                setStatus("Select a workspace, then compare again.");
                return;
            }
            rows = data.rows.map((row) => ({ ...row }));
            renderRows();
            table.hidden = false;
            const inviteCount = rows.filter((r) => r.status === "invite").length;
            setStatus(inviteCount > 0
                ? `${rows.length} member(s) loaded; ${inviteCount} invitation(s) to create.`
                : `${rows.length} member(s) loaded; nothing to invite.`);
        }
        catch (error) {
            if (isCurrent(myEpoch, cred)) {
                setStatus(`Comparison failed: ${error instanceof Error ? error.message : String(error)}`);
            }
        }
        finally {
            busy = false;
            setControlsEnabled(true);
        }
    };
    const handleApply = async () => {
        if (busy)
            return;
        const targets = rows.filter((r) => r.status === "invite" && r.invitation !== "success");
        if (targets.length === 0) {
            setStatus("No invitations to create.");
            return;
        }
        const myEpoch = ++epoch;
        const cred = credential();
        busy = true;
        setControlsEnabled(false);
        let completed = true;
        try {
            for (const row of targets) {
                if (!isCurrent(myEpoch, cred)) {
                    completed = false;
                    break;
                }
                setStatus(`Inviting ${row.email}…`);
                try {
                    const response = await call("invitations", "POST", {
                        email: row.email,
                        role: row.role,
                        only_if_unlisted: true,
                        send_email: emailCheckbox?.checked ?? false,
                    });
                    if (!isCurrent(myEpoch, cred)) {
                        completed = false;
                        break;
                    }
                    const data = (await response.json());
                    if (!isCurrent(myEpoch, cred)) {
                        completed = false;
                        break;
                    }
                    row.invitation = "success";
                    row.delivery = data.delivery;
                    row.privateLink = new URL(data.url ?? data.path, location.href).href;
                    updateInviteCell(row);
                }
                catch (error) {
                    row.invitation = "failed";
                    updateInviteCell(row);
                    completed = false;
                    setStatus(`Invitation for ${row.email} failed: ${error instanceof Error ? error.message : String(error)}. Press the button again to retry.`);
                    break;
                }
            }
            if (completed && isCurrent(myEpoch, cred)) {
                setStatus("Invitations created. Reloading…");
                await reload();
            }
        }
        catch (error) {
            if (isCurrent(myEpoch, cred)) {
                setStatus(`Invitation run failed: ${error instanceof Error ? error.message : String(error)}`);
            }
        }
        finally {
            busy = false;
            setControlsEnabled(true);
        }
    };
    fileInput.addEventListener("change", () => {
        epoch++;
        clearRoster();
        workspaceSelect.textContent = "";
        workspaceField.hidden = true;
        if (emailCheckbox)
            emailCheckbox.checked = false;
        setStatus(fileInput.files?.length ? "" : "Choose a CSV file to begin.");
        setControlsEnabled(!busy);
    });
    workspaceSelect.addEventListener("change", () => {
        epoch++;
        clearRoster();
        setStatus("");
        setControlsEnabled(!busy);
    });
    compareBtn.addEventListener("click", () => {
        void handleCompare();
    });
    applyBtn.addEventListener("click", () => {
        void handleApply();
    });
    if (keyInput) {
        keyInput.addEventListener("input", () => {
            epoch++;
            clearRoster();
            workspaceSelect.textContent = "";
            workspaceField.hidden = true;
            if (emailCheckbox)
                emailCheckbox.checked = false;
            setStatus("");
            setControlsEnabled(!busy);
        });
    }
    setControlsEnabled(true);
}
