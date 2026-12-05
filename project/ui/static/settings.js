(() => {
  const $ = selector => document.querySelector(selector);
  const dialog = $("#settings-dialog");
  const phase2Status = $("#phase2-settings-status");
  const phase2Paths = $("#phase2-settings-paths");
  const phase2Errors = $("#phase2-settings-errors");

  async function getJson(url) {
    const response = await fetch(url, {credentials: "same-origin"});
    const result = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(result.error || `Request failed (${response.status}).`);
    return result;
  }

  async function refreshPhase2() {
    if (!phase2Status) return;
    phase2Status.textContent = "Checking local folder monitoring...";
    try {
      const [config, folders] = await Promise.all([
        getJson("/api/phase2/config"), getJson("/api/phase2/folders")
      ]);
      phase2Status.textContent = `${config.status === "ready" ? "Publishing configuration ready" : "Publishing configuration unavailable"} · Local folder monitoring ${folders.watching ? "active" : "unavailable"}${config.error ? ` · ${config.error}` : ""}`;
      phase2Paths.replaceChildren();
      for (const [label, value] of [["Input", folders.input_path || config.input_path],
        ["Output", config.output_path], ["Images", config.images_path], ["Configuration", config.config_path]]) {
        if (!value) continue;
        const term = document.createElement("dt");
        const description = document.createElement("dd");
        term.textContent = label;
        description.textContent = value;
        phase2Paths.append(term, description);
      }
      phase2Errors.replaceChildren();
      const problems = (folders.events || []).filter(event => ["ambiguous", "invalid", "missing_pair",
        "duplicate_pair", "already_registered", "conflict", "missing_source", "missing_output",
        "unavailable", "failed", "queued_error"].includes(event.status));
      if (config.error) problems.unshift({status: "configuration_error", error: config.error});
      if (!problems.length) {
        const item = document.createElement("li");
        item.textContent = "No current folder synchronization issues.";
        phase2Errors.append(item);
      } else {
        for (const event of problems.slice(-8)) {
          const item = document.createElement("li");
          item.textContent = `${event.folder || event.document_id || "Folder synchronization"}: ${event.error || event.status}`;
          phase2Errors.append(item);
        }
      }
    } catch (error) {
      phase2Status.textContent = `Phase 2 status unavailable: ${error.message}`;
    }
  }

  $("#phase2-settings-refresh")?.addEventListener("click", refreshPhase2);
  $("#settings")?.addEventListener("click", refreshPhase2);
  dialog?.addEventListener("toggle", () => { if (dialog.open) refreshPhase2(); });
})();
