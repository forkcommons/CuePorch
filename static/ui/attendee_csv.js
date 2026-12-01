export function setupAttendeeCsv(request, history = false) {
    const prefix = history ? "#vimeoEventCsv" : "#eventCsv";
    const panel = document.querySelector(prefix + "Settings");
    const form = document.querySelector(prefix + "Form");
    const input = form.elements.namedItem("attendees");
    const fields = document.querySelector(prefix + "Columns");
    const mapping = document.querySelector(prefix + "Mapping");
    const status = document.querySelector(prefix + "Status");
    let destination = "";
    let generation = 0;
    let revision = "";
    let undoToken = null;
    let undoButton = null;
    let undoing = false;
    function clearUndo() {
        if (undoButton) {
            undoButton.remove();
            undoButton = null;
        }
        undoToken = null;
        undoing = false;
    }
    function reset() {
        fields.hidden = true;
        fields.disabled = true;
        mapping.replaceChildren();
        status.textContent = "";
        clearUndo();
    }
    function showUndoButton() {
        if (!undoToken)
            return;
        if (undoButton)
            undoButton.remove();
        undoButton = document.createElement("button");
        undoButton.type = "button";
        undoButton.textContent = "Undo this import";
        undoButton.onclick = async () => {
            if (undoing || !undoToken)
                return;
            const token = undoToken;
            const ticket = generation;
            undoing = true;
            undoButton.disabled = true;
            input.disabled = true;
            fields.disabled = true;
            status.textContent = "Undoing import…";
            try {
                const body = new FormData();
                body.set("undo_token", token);
                const result = await request(destination, "POST", body);
                if (ticket === generation) {
                    status.textContent = `Removed ${result.removed} ${result.removed === 1 ? "row" : "rows"}.`;
                    clearUndo();
                }
            }
            catch (error) {
                if (ticket === generation) {
                    status.textContent = error.message;
                    if (undoButton)
                        undoButton.disabled = false;
                }
            }
            finally {
                if (ticket === generation) {
                    undoing = false;
                    input.disabled = false;
                    fields.disabled = false;
                }
            }
        };
        status.after(undoButton);
    }
    input.onchange = async () => {
        const ticket = ++generation;
        reset();
        if (!destination || !input.files?.length)
            return;
        const body = new FormData(form);
        body.set("preview", "1");
        status.textContent = "Reading the CSV…";
        try {
            const preview = await request(destination, "POST", body);
            if (ticket !== generation)
                return;
            revision = preview.revision;
            for (const field of preview.fields) {
                const label = document.createElement("label");
                label.textContent = field.label;
                const column = document.createElement("select");
                column.name = field.id;
                column.required = field.required;
                column.append(new Option(field.required ? "Choose a column" : "Skip", ""));
                preview.headers.forEach((text, index) => column.append(new Option(text, String(index))));
                column.value = preview.mapping[field.id]?.toString() ?? "";
                label.append(column);
                mapping.append(label);
            }
            fields.hidden = false;
            fields.disabled = false;
            status.textContent = `${preview.rows} attendee ${preview.rows === 1 ? "row" : "rows"}. Check the column matches before importing.`;
        }
        catch (error) {
            if (ticket === generation)
                status.textContent = error.message;
        }
    };
    form.onsubmit = async (event) => {
        event.preventDefault();
        if (undoing || fields.disabled || !input.files?.length)
            return;
        clearUndo();
        const ticket = generation;
        const body = new FormData();
        body.set("attendees", input.files[0]);
        body.set("revision", revision);
        body.set("mapping", JSON.stringify(Object.fromEntries(Array.from(mapping.querySelectorAll("select"))
            .filter(column => column.value !== "").map(column => [column.name, Number(column.value)]))));
        fields.disabled = true;
        input.disabled = true;
        status.textContent = history ? "Archiving Vimeo registrations…" : "Importing attendees…";
        try {
            const result = await request(destination, "POST", body);
            if (ticket === generation) {
                const noun = result.duplicates === 1 ? "row" : "rows";
                const repeats = result.duplicates ? `, ${result.duplicates} duplicate ${noun} combined` : "";
                status.textContent = history
                    ? `${result.added} archived, ${result.updated ?? 0} updated, ${result.existing} unchanged${repeats}.`
                    : `${result.added} added, ${result.existing} already registered${repeats}.`;
                if (result.undo_token) {
                    undoToken = result.undo_token;
                    showUndoButton();
                }
            }
        }
        catch (error) {
            if (ticket === generation)
                status.textContent = error.message;
        }
        finally {
            if (ticket === generation) {
                fields.disabled = false;
                input.disabled = false;
            }
        }
    };
    return (path) => {
        if (destination === path)
            return;
        destination = path;
        if (history)
            panel.hidden = !path;
        generation++;
        panel.open = false;
        form.reset();
        input.disabled = false;
        reset();
    };
}
