"use strict";

const bulk = selector => document.querySelector(selector);
const endpoint = "/api/bulk/batches";
const picker = bulk("#bulk-directory");
const drop = bulk("#bulk-drop");
const chooser = bulk("#bulk-history");
const uploadProgress = bulk("#bulk-upload-progress");
const statusName = {
    checking: "Checking files", ready: "Ready", needs_review: "Needs file review",
    queued: "Queued", processing: "Processing", paused: "Paused", stopped: "Stopped · resumable",
    completed: "Processing Completed", duplicate: "Already submitted", failed: "Failed",
    completed_with_warnings: "Processing Completed · accuracy validation needs review", partial: "Partially completed",
    source_review: "Needs source review", canceled: "Canceled"
};
const stageName = {
    pdf_extraction: "Extracting PDF", diagnostics: "Inspecting PDF pages", rendering: "Rendering PDF pages",
    detection: "Detecting page layout", ocr: "Reading page text", ocr_attempt: "Reading page text",
    extracted: "Extracting PDF text", association: "Matching text to layout", layout: "Reconstructing reading order",
    xml_generation: "Generating XML", assets: "Saving XML assets", validation: "Validating XML",
    pptx: "Proofreading PowerPoint", pptx_analysis: "Comparing presentation to PDF",
    pptx_correction: "Correcting slides", final_validation: "Validating PowerPoint", zip: "Packaging results"
};
const summaryLabels = {
    folders: "Folders", pdf: "Valid PDFs", pptx: "Valid PPTX", complete_pairs: "Complete pairs",
    missing_pdf: "Missing PDF", missing_pptx: "Missing PPTX", invalid: "Invalid files", review: "Need file review",
    duplicate: "Already submitted"
};
const countLabels = {
    total: "Total jobs", queued: "Queued", processing: "Processing", paused: "Paused", stopped: "Stopped",
    completed: "Processing Completed", duplicate: "Already submitted",
    completed_with_warnings: "Processing Completed · accuracy validation needs review",
    failed: "Failed", partial: "Partial",
    source_review: "Source review", canceled: "Canceled"
};
const stamp = new Intl.DateTimeFormat(undefined, {dateStyle: "medium", timeStyle: "short"});
const percent = new Intl.NumberFormat(undefined, {style: "percent", maximumFractionDigits: 1});
let current = new URLSearchParams(location.search).get("batch");
let selection = null;
let busy = false;
let update = 0;
let poll;
let previousMarkup = "";

const bulkControlIcons = {
    pause: '<svg viewBox="0 0 20 20" aria-hidden="true"><circle cx="10" cy="10" r="8"></circle><path d="M8 7v6M12 7v6"></path></svg>',
    resume: '<svg viewBox="0 0 20 20" aria-hidden="true"><circle cx="10" cy="10" r="8"></circle><path d="m8 6 6 4-6 4z"></path></svg>',
    stop: '<svg viewBox="0 0 20 20" aria-hidden="true"><rect x="4" y="4" width="12" height="12" rx="2"></rect></svg>',
    cancel: '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="m5 5 10 10M15 5 5 15"></path></svg>'
};
const bulkActionButton = (action, disabled, job) => `<button type="button" class="job-control-btn ${action}" data-action="${action}" data-job="${job.id}" aria-label="${action} ${escapeText(job.folder)}" title="${action}" ${disabled ? "disabled" : ""}>${bulkControlIcons[action]}<span>${action[0].toUpperCase() + action.slice(1)}</span></button>`;
function confirmBulkAction(action) {
    const dialog = bulk("#job-control-dialog");
    const canceling = action === "cancel";
    dialog.dataset.action = action;
    bulk("#job-control-dialog-title").textContent = canceling ? "Cancel this job?" : "Stop this job?";
    bulk("#job-control-dialog-copy").textContent = canceling ?
        "This folder will not retry automatically. Completed work and saved outputs will remain available." :
        "The folder will stop at its next safe checkpoint. Validated pages will remain saved for resume.";
    bulk("#job-control-confirm").textContent = canceling ? "Cancel job" : "Stop job";
    return new Promise(resolve => {
        dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), {once: true});
        dialog.showModal();
    });
}

async function refreshPhase2Config() {
    const target = bulk("#phase2-config-status");
    if (!target) return;
    try {
        const [config, folders] = await Promise.all([api("/api/phase2/config"), api("/api/phase2/folders")]);
        const attention = (folders.events || []).filter(event => ["ambiguous", "invalid", "missing_pair",
            "duplicate_pair", "already_registered", "conflict", "missing_source", "missing_output",
            "unavailable", "failed", "queued_error"].includes(event.status)).slice(-2);
        target.className = config.status === "ready" && !attention.length ? "layout-ready" : "bulk-error";
        target.textContent = (config.status === "ready" ?
            "Phase 2 destinations ready" :
            `Phase 2 publishing unavailable · ${config.error}`) +
            (folders.watching ? " · Local folder monitoring active" : " · Local folder monitoring unavailable") +
            (attention.length ? " · Folder attention: " + attention.map(event =>
                `${event.folder || event.document_id || "document"}: ${event.error || event.status}`).join("; ") : "");
    } catch (error) {
        target.className = "bulk-error";
        target.textContent = `Phase 2 configuration could not be checked · ${error.message}`;
    }
}

function escapeText(value) {
    return String(value ?? "").replace(/[&<>"']/g, character =>
        ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[character]);
}

async function api(url, options) {
    const response = await fetch(url, options);
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "The local workspace could not complete the request.");
    return data;
}

function message(text = "", error = false) {
    const node = bulk("#bulk-message");
    node.textContent = text;
    node.toggleAttribute("data-error", error);
}

function setBusy(value) {
    busy = value;
    for (const selector of ["#bulk-drop", "#bulk-history", "#bulk-new", "#bulk-phase", "#bulk-engine", "#bulk-language"]) {
        bulk(selector).disabled = value;
    }
}

function chooseBatch(id) {
    current = id;
    const url = new URL(location.href);
    if (id) url.searchParams.set("batch", id);
    else url.searchParams.delete("batch");
    history.replaceState(null, "", url);
    chooser.value = id || "";
}

async function historyList() {
    const {batches} = await api(endpoint);
    chooser.replaceChildren(new Option("Select a batch", ""));
    for (const batch of batches) {
        chooser.add(new Option(`${stamp.format(new Date(batch.created))} · Phase ${batch.phase} · ${batch.folders} folders`, batch.id));
    }
    chooser.value = current || "";
}

function selectedFolders(fileList) {
    const groups = new Map();
    for (const file of fileList) {
        const path = file.webkitRelativePath.split("/");
        if (path.length < 2) throw new Error("This browser did not supply relative paths. Try dropping the folder.");
        const name = path.length === 2 ? path[0] : path[1];
        if (!groups.has(name)) groups.set(name, {name, files: []});
        groups.get(name).files.push({file, nested: path.length > 3});
    }
    return [...groups.values()];
}

function readDirectory(entry) {
    const reader = entry.createReader();
    return new Promise((resolve, reject) => {
        const items = [];
        function read() {
            reader.readEntries(entries => {
                if (entries.length === 0) resolve(items);
                else {
                    items.push(...entries);
                    read();
                }
            }, reject);
        }
        read();
    });
}

async function findFiles(entries, nested = false) {
    const files = [];
    for (const entry of entries) {
        if (entry.isDirectory) {
            const children = await readDirectory(entry);
            files.push(...await findFiles(children, true));
        } else {
            const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
            files.push({file, nested});
        }
        if (files.length > 2000) throw new Error("Select at most 2,000 files in one batch.");
    }
    return files;
}

async function droppedFolders(entries) {
    const groups = [];
    if (!entries.length || entries.some(entry => !entry?.isDirectory)) {
        throw new Error("Drop folders containing PDF and PowerPoint files, or choose a parent folder.");
    }
    for (const entry of entries) {
        const children = await readDirectory(entry);
        const directories = children.filter(child => child.isDirectory);
        const loose = children.filter(child => child.isFile);
        if (loose.length || !directories.length) groups.push({name: entry.name, files: await findFiles(loose)});
        for (const directory of directories) {
            groups.push({name: directory.name, files: await findFiles(await readDirectory(directory))});
        }
    }
    return groups;
}

function statCards(labels, values) {
    return Object.entries(labels).map(([key, label]) =>
        `<div><dt>${label}</dt><dd>${values[key]}</dd></div>`).join("");
}

function fileList(files, kind) {
    return files.filter(file => file.kind === kind).map(file => `<div class="bulk-file">${escapeText(file.name)}
        ${file.error ? `<small class="bulk-error">${escapeText(file.error)}</small>` : ""}
        </div>`).join("") || '<span aria-label="Missing">—</span>';
}

function liveProgress(job) {
    if (job.status === "queued") return job.pending === "retry" ?
        "Retry queued · reprocessing affected pages from the saved pair" : "Queued · waiting for a worker";
    if (job.status === "source_review") return "Source review required · processing paused";
    if (job.draft_output) return job.correction_review_count ?
        "Draft XML and PowerPoint ready · PowerPoint corrections need review" :
        "Draft XML and PowerPoint ready · source review required";
    if (job.status === "completed") return "Processing Completed · final ZIP is ready";
    if (job.status === "completed_with_warnings") return "Processing Completed · final ZIP is ready · accuracy validation needs review";
    if (job.status === "failed") return "Failed · retry uses the saved PDF and PowerPoint";
    if (job.status === "partial") return "Partial output · retry uses the saved PDF and PowerPoint";
    if (job.status === "canceled") return "Canceled";
    if (job.status !== "processing") return job.status === "ready" ? "Ready to start" : "Waiting for file review";
    const label = stageName[job.stage] || "Starting the saved pair";
    const slides = job.slide_count > 0 && job.slide >= 0;
    const pages = job.page_count > 0;
    const total = slides ? job.slide_count : job.page_count;
    const done = slides ? job.slide : job.pages;
    const unit = slides ? "slides" : "PDF pages";
    const progressText = slides || pages ? `${done} / ${total} ${unit} · ${Math.round(done / total * 100)}%` : "";
    return `${label}${slides || pages ? `<small>${progressText}</small>
        <progress aria-label="${label}" value="${done}" max="${total}"></progress>` :
        `<progress aria-label="${label}"></progress>`}`;
}

function jobRow(job, phase) {
    const issues = [...job.issues, ...job.files.filter(file => file.kind === "unexpected")
        .map(file => file.name + " — " + file.error)];
    const sourceReview = job.source_review;
    const sourceReviewItems = sourceReview?.checks?.length ? sourceReview.checks :
        [...(sourceReview?.items || []), ...(sourceReview?.issues || [])];
    const validation = job.source_validation;
    const validationChecks = validation?.checks || [];
    const sourceWarnings = job.source_warnings || [];
    const tokenEvidence = evidence => {
        const missing = (evidence?.missing_source_tokens || []).slice(0, 10);
        const added = (evidence?.added_extracted_tokens || []).slice(0, 10);
        return [missing.length ? `PDF text not represented: ${missing.join(", ")}` : "",
            added.length ? `Extra extracted text: ${added.join(", ")}` : ""].filter(Boolean).join(". ");
    };
    const reviewLabel = item => ({
        source_extraction_requires_review: "Source extraction needs review",
        unmatched_native_pdf_number: "A number in the PDF text layer was not matched",
        unverified_formula_transcription: "Formula transcription is unverified",
        no_source_blocks: "No source text blocks were recovered",
        content_changed: "XML text differs from extracted source text",
        numerical_discrepancy: "Numbers differ between XML and extracted text",
        reordered_content: "XML content order differs from extracted source order"
    })[item.kind || item.category] || String(item.category || item.kind || "Source evidence needs review").replaceAll("_", " ");
    const reviewDetails = sourceReviewItems.map(item => {
        const page = item.page ? `Page ${item.page}: ` : "";
        const reason = (item.reasons || []).join(" ") || item.reason || "";
        const node = item.node ? ` (${item.node})` : "";
        const status = item.status ? ` [${String(item.status).replaceAll("_", " ")}]` : "";
        const values = valueMap => Object.entries(valueMap || {}).map(([value, count]) =>
            `${value}${count > 1 ? ` × ${count}` : ""}`).join(", ");
        const evidence = item.values ? ` PDF values not matched: ${values(item.values)}.` :
            item.missing || item.added ? ` Missing: ${values(item.missing)}. Added: ${values(item.added)}.` : "";
        const nativeText = tokenEvidence(item.evidence?.native_text_check || item.evidence);
        const support = [item.evidence?.review_reasons?.join(" ") ||
            (item.evidence?.health ? `Page health: ${item.evidence.health}.` : ""), nativeText]
            .filter(Boolean).join(" ");
        return `<li>${escapeText(page + reviewLabel(item) + status + node +
            (reason ? ` — ${reason}` : "") + evidence + (support ? ` ${support}` : ""))}</li>`;
    }).join("");
    const blockedPages = sourceReview?.blocking_pages || [];
    const sourceSummary = sourceReview?.summary || {};
    const sourceReviewMarkup = job.status === "source_review" || (job.draft_output && job.has_source_warnings) ?
        `<details class="bulk-review-details"><summary>${job.draft_output ? "Draft output source warnings" : "Why export is blocked"} (${sourceReviewItems.length} source checks · ${sourceSummary.recoverable_errors || 0} recoverable · ${sourceSummary.critical_errors || 0} critical)</summary>
            ${blockedPages.length ? `<p>Reprocess pages ${escapeText(blockedPages.join(", "))} to recover missing or inconsistent content.</p>` : ""}
            ${reviewDetails ? `<ul>${reviewDetails}</ul>` : "<p>Open View results for the source review report.</p>"}
        </details>` : "";
    const validationMarkup = validation ? (() => {
        const summary = validation.summary || {};
        const recovery = validation.automatic_recovery || {};
        const recoveryCount = (recovery.targeted_retry_pages || []).length +
            (recovery.ocr_fallback_pages || []).length +
            (recovery.verified_equations || 0) + (recovery.powerpoint_corrections_applied || 0);
        const checks = validationChecks.map(check => {
            const evidence = Array.isArray(check.evidence) ? check.evidence : [];
            const evidenceText = evidence.slice(0, 3).map(item => {
                if (typeof item === "string") return item;
                const mismatch = tokenEvidence(item);
                if (mismatch) return `${item?.page ? `Page ${item.page}: ` : ""}${mismatch}`;
                if (item?.kind || item?.category) return item.reason || item.kind || item.category;
                if (item?.page) return `Page ${item.page}${item.review_reasons?.length ? `: ${item.review_reasons.join(" ")}` : ""}`;
                if (item?.valid_bounding_boxes !== undefined) return `${item.valid_bounding_boxes} boxes checked`;
                return item?.scope || item?.basis || "";
            }).filter(Boolean).join("; ");
            const checked = check.checked ?? 0, expected = check.expected ?? 0;
            return `<li>${escapeText(String(check.category || "Validation check").replaceAll("_", " "))}: ${escapeText(String(check.status || "unknown").replaceAll("_", " "))} (${checked}/${expected})${evidenceText ? ` · ${escapeText(evidenceText)}` : ""}</li>`;
        }).join("");
        const failed = (summary.recoverable_errors || 0) + (summary.critical_errors || 0);
        return `<small>${summary.total || validationChecks.length} validation checks: ${summary.passed || 0} passed, ${summary.warnings || 0} warnings, ${failed} failed, ${summary.not_executed || 0} not run.</small>
            <details class="bulk-review-details"><summary>Validation evidence${recoveryCount ? ` · ${recoveryCount} automatic recoveries or corrections` : ""}</summary>
            <p>${escapeText(validation.accuracy_claim || "Accuracy has not been measured against an independent labelled reference.")}</p>
            ${checks ? `<ul>${checks}</ul>` : "<p>No validation results were saved.</p>"}</details>`;
    })() : "";
    const sourceWarningDetails = sourceWarnings.map(item => {
        const page = item.page ? `Page ${item.page}: ` : "";
        const reason = (item.reasons || []).join(" ") || item.reason || "";
        return `<li>${escapeText(page + String(item.kind || "Source warning").replaceAll("_", " ") +
            (reason ? ` — ${reason}` : ""))}</li>`;
    }).join("");
    const sourceWarningsMarkup = sourceWarnings.length ?
        `<details class="bulk-review-details"><summary>${sourceWarnings.length} non-blocking source warning${sourceWarnings.length === 1 ? "" : "s"}</summary>
            <ul>${sourceWarningDetails}</ul></details>` : "";
    const statusError = job.draft_output ? job.correction_review_count && !job.has_source_warnings ?
        "Draft outputs were generated. Review PowerPoint corrections before treating them as final." :
        "Draft outputs were generated. Verify source warnings before treating them as final." :
        job.status === "source_review" ?
            "XML structure passed validation; source evidence still needs review before export." :
            ["queued", "processing", "paused", "stopped"].includes(job.status) ? "" : job.error;
    const controls = job.status === "processing" ? [
        bulkActionButton("pause", job.control !== "run", job), bulkActionButton("stop", false, job),
        bulkActionButton("cancel", false, job)
    ] : job.status === "paused" ? [bulkActionButton("resume", false, job),
        bulkActionButton("stop", false, job), bulkActionButton("cancel", false, job)] :
        job.status === "stopped" ? [bulkActionButton("resume", false, job), bulkActionButton("cancel", false, job)] :
            job.status === "queued" ? [bulkActionButton("cancel", false, job)] : [];
    return `<tr><th scope="row">${escapeText(job.folder)}
        ${issues.length ? `<details data-folder="${job.id}"><summary>File issues</summary>
            <ul>${issues.map(issue => `<li>${escapeText(issue)}</li>`).join("")}</ul></details>` : ""}
        </th><td>${fileList(job.files, "pdf")}</td><td>${fileList(job.files, "pptx")}</td>
        <td><span class="history-status ${job.status}">${statusName[job.status]}</span>
            ${statusError ? `<small class="bulk-error">${escapeText(statusError)}</small>` : ""}
            ${sourceReviewMarkup}
            ${validationMarkup}
            ${sourceWarningsMarkup}
            ${job.correction_review_count ? `<small>${job.correction_review_count} PowerPoint correction${job.correction_review_count === 1 ? "" : "s"} need review</small>` : ""}
            ${phase === "2" && job.publication_status ? `<small>Phase 2 output ${escapeText(({delivered_review_required: "Delivered — Review Required", delivered_validation_passed: "Delivered — Validation Passed"})[job.publication_delivery_status] || job.publication_status)}${job.publication_error ? ` · ${escapeText(job.publication_error)}` : ""}</small>` : ""}
            ${job.visual_check_count ? `<small>${job.visual_check_count} saved change${job.visual_check_count === 1 ? "" : "s"} need a visual check</small>` : ""}</td>
        <td>${liveProgress(job)}</td>
        <td><div class="bulk-actions">
        ${job.view ? `<a id="view-${job.id}" href="${job.view}" target="_blank" rel="noopener">View results</a>` : ""}
        ${Object.entries(job.downloads).map(([kind, url]) => {
            const label = `${job.draft_output ? "Draft " : ""}${kind.toUpperCase()}`;
            return `<a id="${kind}-${job.id}" href="${url}" aria-label="Download ${label} for ${escapeText(job.folder)}">${label}</a>`;
        }).join("")}
        ${job.can_retry ? `<label class="bulk-retry">Retry OCR with <select aria-label="OCR engine for retry" data-retry-engine="${job.id}"><option value="automatic">Automatic fallback</option><option value="glm-ocr">GLM-OCR</option><option value="paddleocr-vl">PaddleOCR-VL</option><option value="paddleocr">PaddleOCR</option></select></label>
            <button id="retry-${job.id}" class="bulk-text-button" data-action="retry" data-job="${job.id}">${job.status === "canceled" ? "Requeue" : "Retry"}</button>` : ""}
        ${controls.join("")}
        </div></td></tr>`;
}

function render(batch) {
    bulk("#bulk-intake").hidden = Boolean(batch);
    bulk("#bulk-review").hidden = !batch;
    bulk("#bulk-resume-upload").hidden = Boolean(!selection || !batch?.summary.pending || busy);
    if (!batch) return;
    const {started, summary, counts} = batch;
    bulk("#bulk-review-heading").textContent = started ? "Processing queue" : "Folder review";
    bulk("#bulk-batch-meta").textContent = `Phase ${batch.phase} · ${stamp.format(new Date(batch.created))}`;
    const start = bulk("#bulk-start");
    start.hidden = Boolean(started);
    start.disabled = busy || !summary.complete_pairs || Boolean(summary.pending);
    bulk("#bulk-cancel").hidden = !counts.queued;
    const download = bulk("#bulk-download");
    download.hidden = !batch.download;
    if (batch.download) download.href = batch.download;
    bulk("#bulk-summary").innerHTML = statCards(summaryLabels, summary);
    const countDisplay = bulk("#bulk-counts");
    countDisplay.hidden = !started;
    bulk("#bulk-quality").hidden = !started;
    if (started) {
        countDisplay.innerHTML = statCards(countLabels, counts);
        const finished = counts.completed + counts.completed_with_warnings + counts.failed + counts.partial + counts.duplicate;
        bulk("#bulk-failure-rate").textContent = finished ? percent.format(counts.failed / finished) : "—";
        bulk("#bulk-failure-detail").textContent = finished
            ? `${counts.failed} of ${finished} finished ${finished === 1 ? "job" : "jobs"} failed`
            : "Awaiting finished jobs";
    }
    const list = bulk("#bulk-jobs");
    const markup = batch.jobs.map(job => jobRow(job, batch.phase)).join("");
    if (markup === previousMarkup) return;
    const focused = list.contains(document.activeElement) && document.activeElement.id;
    const open = new Set([...list.querySelectorAll("details[open]")].map(node => node.dataset.folder));
    list.innerHTML = previousMarkup = markup;
    for (const node of list.querySelectorAll("details")) node.open = open.has(node.dataset.folder);
    if (focused) document.getElementById(focused)?.focus({preventScroll: true});
}

async function refresh({reportError = true} = {}) {
    clearTimeout(poll);
    const revision = ++update;
    if (!current) return render(null);
    try {
        const batch = await api(`${endpoint}/${current}`);
        if (revision !== update) return;
        render(batch);
        if (batch.counts.processing || batch.counts.queued || batch.counts.source_review) {
            poll = setTimeout(() => refresh(), 2000);
        }
        if (batch.summary.pending && !busy && !selection) {
            message("This upload was interrupted. Choose New batch to select the folders again.");
        }
    } catch (error) {
        if (revision === update && reportError) {
            message(error.message, true);
            poll = setTimeout(() => refresh({reportError: false}), 3000);
        }
    }
}

async function uploadSelection() {
    if (!selection) return;
    const {id, groups, options} = selection;
    const batch = await api(endpoint, {method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({id, ...options, folders: groups.map(group => ({name: group.name,
            files: group.files.map(({file, nested}) => ({name: file.name, size: file.size, nested}))}))})});
    chooseBatch(id);
    let remaining = batch.summary.pending;
    const total = remaining;
    uploadProgress.max = Math.max(1, total);
    uploadProgress.value = 0;
    uploadProgress.hidden = !remaining;
    render(batch);
    await historyList();
    for (const [index, job] of batch.jobs.entries()) {
        for (const [position, entry] of job.files.entries()) {
            if (entry.status !== "pending") continue;
            message(`Checking files · ${total - remaining} of ${total} uploaded`);
            const form = new FormData();
            form.append("file", groups[index].files[position].file);
            await api(`${endpoint}/${id}/files/${entry.id}`, {method: "PUT", body: form});
            uploadProgress.value = total - --remaining;
        }
    }
    selection = null;
    message("Files checked. Review the pairs before starting.");
}

async function intake(loadGroups) {
    if (busy) return;
    setBusy(true);
    message("Reading selected folders…");
    try {
        if (loadGroups) {
            const groups = await loadGroups();
            if (!groups.length) throw new Error("Choose at least one folder containing files.");
            selection = {groups, id: crypto.randomUUID().replaceAll("-", ""), options: {
                phase: bulk("#bulk-phase").value, ocr_engine: bulk("#bulk-engine").value,
                ocr_language: bulk("#bulk-language").value}};
        }
        await uploadSelection();
    } catch (error) {
        message(error.message, true);
    } finally {
        uploadProgress.hidden = true;
        setBusy(false);
        await refresh({reportError: false});
    }
}

async function action(path, button) {
    if (button.disabled) return;
    const controlAction = button.dataset.action;
    if (["stop", "cancel"].includes(controlAction) && !(await confirmBulkAction(controlAction))) return;
    button.disabled = true;
    try {
        const retryJob = controlAction === "retry" ? button.dataset.job : null;
        const engine = retryJob ? bulk(`[data-retry-engine="${retryJob}"]`)?.value : null;
        const options = retryJob ? {method: "POST", headers: {"Content-Type": "application/json"},
            body: JSON.stringify({ocr_engine: engine})} : {method: "POST"};
        const requestPath = ["pause", "resume", "stop"].includes(controlAction) ?
            `${endpoint}/${current}/jobs/${button.dataset.job}/control/${controlAction}` : `${endpoint}/${current}/${path}`;
        const result = await api(requestPath, options);
        message(path.endsWith("cancel") ? `${result.canceled} pending job${result.canceled === 1 ? "" : "s"} canceled.` : "");
    } catch (error) {
        message(error.message, true);
    } finally {
        button.disabled = false;
        await refresh();
    }
}

drop.onclick = () => picker.click();
picker.onchange = () => {
    const groups = [...picker.files];
    picker.value = "";
    if (groups.length) intake(() => selectedFolders(groups));
};
drop.ondragover = event => { event.preventDefault(); if (!busy) drop.dataset.dragging = "true"; };
drop.ondragleave = () => delete drop.dataset.dragging;
drop.ondrop = event => {
    event.preventDefault();
    delete drop.dataset.dragging;
    if (busy) return;
    const entries = [...event.dataTransfer.items].filter(item => item.kind === "file")
        .map(item => item.getAsEntry?.() || item.webkitGetAsEntry?.());
    intake(() => droppedFolders(entries));
};
chooser.onchange = () => { selection = null; message(); chooseBatch(chooser.value); refresh(); };
bulk("#bulk-new").onclick = () => { selection = null; message(); chooseBatch(null); refresh(); drop.focus(); };
bulk("#bulk-resume-upload").onclick = () => intake();
bulk("#bulk-start").onclick = event => action("start", event.currentTarget);
bulk("#bulk-cancel").onclick = event => action("cancel", event.currentTarget);
bulk("#bulk-jobs").onclick = event => {
    const button = event.target.closest("button[data-action]");
    if (button) {
        const actionPath = button.dataset.action === "cancel" ? `jobs/${button.dataset.job}/cancel` :
            `jobs/${button.dataset.job}/${button.dataset.action}`;
        action(actionPath, button);
    }
};
historyList().then(() => refresh()).catch(error => message(error.message, true));
refreshPhase2Config();
setInterval(refreshPhase2Config, 30000);
