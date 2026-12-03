(() => {
    "use strict";

    const panel = document.getElementById("cleanup-charge-batch");
    if (!panel) return;

    const search = document.getElementById("cleanup-charge-search");
    const account = document.getElementById("cleanup-charge-account");
    const review = document.getElementById("cleanup-charge-preview");
    const confirm = document.getElementById("cleanup-charge-apply");
    const clear = document.getElementById("cleanup-charge-clear");
    const refresh = document.getElementById("cleanup-charge-refresh");
    const message = document.getElementById("cleanup-charge-message");
    const count = document.getElementById("cleanup-charge-count");
    const results = document.getElementById("cleanup-charge-results");
    const boxes = Array.from(document.querySelectorAll(".cleanup-charge-row"));
    const limit = Number(panel.dataset.maxRows);
    const storageKey = "samchat.cleanup.charge." + panel.dataset.actor;
    const endpoint = "/admin/gastos/sin-cuenta-contable/cuenta-cargo/";
    const uuidPattern = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

    let saved = [];
    try {
        const parsed = JSON.parse(sessionStorage.getItem(storageKey) || "[]");
        if (Array.isArray(parsed)) {
            saved = parsed.filter(id => typeof id === "string" && uuidPattern.test(id)).slice(0, limit);
        }
    } catch {
        // Selection remains available for the current page if storage is disabled.
    }
    const selected = new Set(saved);
    let plan = null;
    let busy = false;

    function syncControls() {
        count.textContent = selected.size + " gastos seleccionados";
        for (const box of boxes) {
            box.checked = selected.has(box.value);
            box.disabled = busy;
        }
        search.disabled = busy;
        account.disabled = busy;
        review.disabled = busy || !account.value || !selected.size;
        clear.disabled = busy || !selected.size;
        confirm.disabled = busy;
        confirm.hidden = !plan;
        for (const button of results.querySelectorAll("button")) button.disabled = busy;
    }

    function saveSelection() {
        try {
            sessionStorage.setItem(storageKey, JSON.stringify(Array.from(selected)));
        } catch {
            // The current selection is still held in memory.
        }
    }

    function invalidatePreview() {
        plan = null;
        results.hidden = true;
        results.replaceChildren();
        message.textContent = "";
        syncControls();
    }

    function normalize(value) {
        return value.normalize("NFD").replace(/[\u0300-\u036f]/g, "")
            .toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
    }

    function updateAccounts() {
        const query = normalize(search.value);
        const matches = [];
        if (query.length >= 2) {
            for (const item of cuentasContables) {
                if (normalize(item.codigo + " " + item.nombre).includes(query)) {
                    matches.push(item);
                }
            }
            matches.sort((a, b) => Number(normalize(b.codigo) === query) -
                Number(normalize(a.codigo) === query));
        }
        account.replaceChildren(new Option("Elige una cuenta activa", ""));
        for (const item of matches.slice(0, 50)) {
            account.add(new Option(item.codigo + " · " + item.nombre, item.id));
        }
        invalidatePreview();
        if (query.length >= 2 && !matches.length) {
            message.textContent = "No hay una cuenta activa que coincida con «" +
                search.value.trim() + "». Verifica el código en el catálogo contable.";
        }
    }

    async function send(action, payload) {
        const response = await fetch(endpoint + action, {
            method: "POST",
            headers: {"Content-Type": "application/json", "X-Cleanup-CSRF": panel.dataset.csrf},
            body: JSON.stringify(payload),
        });
        if (!response.ok) {
            const error = await response.json().catch(() => ({}));
            const issue = new Error(typeof error.detail === "string" ?
                error.detail : "No se pudo procesar la selección. Intenta de nuevo.");
            issue.status = response.status;
            throw issue;
        }
        return response.json();
    }

    function render(data, preview) {
        const table = document.createElement("table");
        const headings = table.createTHead().insertRow();
        for (const label of ["Informe", "Gasto", "Cuenta actual", "Cuenta elegida", "Resultado", "Acción"]) {
            const th = document.createElement("th");
            th.scope = "col";
            th.textContent = label;
            headings.append(th);
        }
        const body = table.createTBody();
        const labels = {ready: "Listo para confirmar", updated: "Asignada",
            unchanged: "Ya tenía esa cuenta", pending: "Pendiente"};
        for (const item of data.rows) {
            const row = body.insertRow();
            for (const value of [
                item.report || "—", item.reference || item.expense_id, item.previous,
                data.account, item.reason || labels[item.status],
            ]) {
                row.insertCell().textContent = value;
            }
            const action = row.insertCell();
            if (preview) {
                const remove = document.createElement("button");
                remove.type = "button";
                remove.className = "secondary";
                remove.textContent = "Quitar";
                remove.setAttribute("aria-label", "Quitar gasto " + (item.reference || item.expense_id));
                remove.addEventListener("click", () => {
                    selected.delete(item.expense_id);
                    saveSelection();
                    invalidatePreview();
                    if (selected.size) requestPreview();
                });
                action.append(remove);
            }
        }
        results.replaceChildren(table);
        results.hidden = false;
    }

    async function requestPreview() {
        if (busy || !account.value || !selected.size) return;
        busy = true;
        plan = null;
        syncControls();
        message.textContent = "Preparando vista previa…";
        try {
            const data = await send("preview", {
                account_id: account.value, expense_ids: Array.from(selected),
            });
            plan = data.rows.some(row => row.status === "ready") ? data : null;
            render(data, true);
            message.textContent = plan ?
                "Revisa las cuentas antes de confirmar." : "No hay gastos disponibles para asignar.";
        } catch (error) {
            results.hidden = true;
            message.textContent = error.message;
        } finally {
            busy = false;
            syncControls();
        }
    }

    for (const box of boxes) {
        box.addEventListener("change", () => {
            if (box.checked && selected.size >= limit) {
                box.checked = false;
                message.textContent = "Revisa hasta " + limit + " gastos por lote.";
                return;
            }
            if (box.checked) selected.add(box.value);
            else selected.delete(box.value);
            saveSelection();
            invalidatePreview();
        });
    }
    clear.addEventListener("click", () => {
        selected.clear();
        saveSelection();
        invalidatePreview();
    });
    search.addEventListener("input", updateAccounts);
    account.addEventListener("change", invalidatePreview);
    review.addEventListener("click", requestPreview);
    confirm.addEventListener("click", async () => {
        if (!plan || busy) return;
        busy = true;
        syncControls();
        message.textContent = "Guardando la cuenta de cargo…";
        try {
            const receipt = await send("apply", {preview_token: plan.preview_token});
            plan = null;
            for (const item of receipt.rows) {
                if (item.status === "pending") continue;
                selected.delete(item.expense_id);
                if (item.status === "updated") {
                    const row = document.getElementById("row-" + item.expense_id);
                    if (row) {
                        row.nextElementSibling?.remove();
                        row.remove();
                    }
                }
            }
            saveSelection();
            render(receipt, false);
            refresh.hidden = false;
            const updated = receipt.rows.filter(row => row.status === "updated").length;
            message.textContent = updated + " actualizados · " + selected.size +
                " pendientes. Comprobante " + receipt.operation_id + ".";
        } catch (error) {
            if (error.status === 409) plan = null;
            message.textContent = error.message;
        } finally {
            busy = false;
            syncControls();
        }
    });
    updateAccounts();
})();
