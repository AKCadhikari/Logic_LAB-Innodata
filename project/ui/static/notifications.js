(() => {
  const panel = document.getElementById("email-notifications-panel");
  if (!panel) return;

  const $ = selector => panel.querySelector(selector);
  const configStatus = $("#email-config-status");
  const previewButton = $("#email-preview-latest");
  const verifyButton = $("#email-verify-account");
  const previewStatus = $("#email-preview-status");
  const previewLink = $("#email-preview-link");
  const previewFrame = $("#email-preview-frame");
  const list = $("#email-notifications-list");

  async function request(url, options) {
    const response = await fetch(url, {credentials: "same-origin", ...options});
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `Request failed (${response.status}).`);
    return data;
  }

  function link(url, label) {
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.target = "_blank";
    anchor.rel = "noopener";
    anchor.textContent = label;
    return anchor;
  }

  function showConfig(config) {
    const values = config.config || {};
    $("#email-from").textContent = values.from || "Not configured";
    $("#email-to").textContent = (values.to || []).join("; ") || "Not configured";
    $("#email-cc").textContent = (values.cc || []).join("; ") || "None";
    const verification = config.outlook_account_verification || {};
    $("#email-outlook-connection").textContent = verification.connection ||
      (verification.status && verification.status !== "not_checked" ? "unavailable" : "Not checked");
    $("#email-sender-verification").textContent = verification.status === "sender_verified"
      ? `Verified: ${verification.account}` : verification.error || verification.status || "Not checked";
    configStatus.textContent = config.error || (values.enabled
      ? "Email notifications are enabled. Settings are read again before each notification."
      : "Email notifications are disabled.");
  }

  async function refresh() {
    try {
      const [config, result] = await Promise.all([
        request("/api/email/config"), request("/api/notifications?hide_sent=1")
      ]);
      showConfig(config);
      list.replaceChildren();
      const notifications = result.notifications.filter(item => item.status !== "sent_confirmed");
      if (!notifications.length) {
        const empty = document.createElement("li");
        empty.textContent = "No pending or failed notifications.";
        list.append(empty);
      }
      for (const item of notifications) {
        const row = document.createElement("li");
        row.className = "email-notification-row";
        const details = document.createElement("div");
        const title = document.createElement("strong");
        title.textContent = `${item.name}: ${item.status.replaceAll("_", " ")}`;
        const subject = document.createElement("p");
        subject.textContent = item.subject;
        details.append(title, subject);
        if (item.error) {
          const error = document.createElement("p");
          error.textContent = item.error;
          details.append(error);
        }
        const actions = document.createElement("div");
        actions.className = "email-notification-actions";
        if (item.preview_url) actions.append(link(item.preview_url, "Open preview"));
        if (item.retryable) {
          const retry = document.createElement("button");
          retry.type = "button";
          retry.className = "btn";
          retry.textContent = "Retry failed notification";
          retry.title = "Submits this saved completion message to the verified Classic Outlook account.";
          retry.addEventListener("click", async () => {
            retry.disabled = true;
            try {
              await request(`/api/notifications/${encodeURIComponent(item.id)}/retry`, {method: "POST"});
              previewStatus.textContent = "Retry queued for Classic Outlook.";
              await refresh();
            } catch (error) {
              previewStatus.textContent = error.message;
              retry.disabled = false;
            }
          });
          actions.append(retry);
        }
        row.append(details, actions);
        list.append(row);
      }
    } catch (error) {
      configStatus.textContent = error.message;
    }
  }

  verifyButton?.addEventListener("click", async () => {
    verifyButton.disabled = true;
    previewStatus.textContent = "Checking the active Classic Outlook profile and configured sender...";
    try {
      const result = await request("/api/email/verify-account", {method: "POST"});
      previewStatus.textContent = result.status === "sender_verified"
        ? `Sender verified in the active Outlook profile: ${result.account}. No email was sent.`
        : result.error || "The sender could not be verified.";
      await refresh();
    } catch (error) {
      previewStatus.textContent = error.message;
      await refresh();
    } finally {
      verifyButton.disabled = false;
    }
  });

  previewButton.addEventListener("click", async () => {
    previewButton.disabled = true;
    previewLink.hidden = true;
    previewFrame.hidden = true;
    previewFrame.removeAttribute("src");
    previewStatus.textContent = "Preparing a local preview from the latest saved result…";
    try {
      const result = await request("/api/email/preview", {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"});
      previewLink.href = result.preview_url;
      previewLink.hidden = false;
      previewFrame.src = result.preview_url;
      previewFrame.hidden = false;
      previewStatus.textContent = `Preview ready: ${result.subject}. No email was sent.`;
    } catch (error) {
      previewStatus.textContent = error.message;
    } finally {
      previewButton.disabled = false;
    }
  });

  refresh();
})();
