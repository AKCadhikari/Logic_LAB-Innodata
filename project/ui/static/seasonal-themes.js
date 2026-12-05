(() => {
  "use strict";

  const STORAGE_KEY = "docusync.appearance.monthly-seasonal-themes.v1";
  const THEMES = [
    {id: "january", label: "January – Thai Pongal"},
    {id: "february", label: "February – Independence"},
    {id: "march", label: "March – Islamic Cultural Celebration"},
    {id: "april", label: "April – Sinhala & Tamil New Year"},
    {id: "may", label: "May – Vesak"},
    {id: "june", label: "June – Poson"},
    {id: "july", label: "July – Tropical Nature"},
    {id: "august", label: "August – Cultural Heritage"},
    {id: "september", label: "September – Nature & Harvest"},
    {id: "october", label: "October – Autumn and Nature"},
    {id: "november", label: "November – Deepavali-inspired Celebration"},
    {id: "december", label: "December – Christmas & Winter"}
  ];
  const defaults = Object.freeze({enabled: false, theme: "automatic", animations: true});
  const root = document.documentElement;
  const reducedMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)");
  const enabledControl = document.getElementById("seasonal-themes-enabled");
  const themeControl = document.getElementById("seasonal-theme-select");
  const animationsControl = document.getElementById("seasonal-animations-enabled");
  const options = document.getElementById("seasonal-theme-options");
  const note = document.getElementById("seasonal-motion-note");
  const status = document.getElementById("seasonal-theme-status");
  const decoration = document.getElementById("seasonal-decoration");
  let preference = readPreference();
  let midnightTimer;

  function readPreference() {
    try {
      const value = JSON.parse(localStorage.getItem(STORAGE_KEY) || "null");
      const validTheme = value?.theme === "automatic" || THEMES.some(theme => theme.id === value?.theme);
      return {
        enabled: value?.enabled === true,
        theme: validTheme ? value.theme : defaults.theme,
        animations: value?.animations !== false
      };
    } catch (_) {
      return {...defaults};
    }
  }

  function savePreference() {
    try { localStorage.setItem(STORAGE_KEY, JSON.stringify(preference)); }
    catch (_) { /* The active tab still applies the preference if storage is unavailable. */ }
  }

  function currentTheme() {
    if (preference.theme !== "automatic") return THEMES.find(theme => theme.id === preference.theme) || THEMES[0];
    return THEMES[new Date().getMonth()];
  }

  function updateControls() {
    if (enabledControl) enabledControl.checked = preference.enabled;
    if (themeControl) themeControl.value = preference.theme;
    if (animationsControl) animationsControl.checked = preference.animations;
    if (options) options.hidden = !preference.enabled;
    if (note) note.textContent = reducedMotion?.matches
      ? "Animations are paused because your system requests reduced motion."
      : "Slow decorative motion. Your system's reduced-motion preference is always respected.";
  }

  function processingIsActive() {
    return Boolean(document.querySelector(
      "#paired-progress:not([hidden]), #bulk-feedback progress:not([hidden]), " +
      "#bulk-jobs progress:not([hidden]), #home-pdf-progress:not([hidden]), #home-pptx-progress:not([hidden]), " +
      "#bulk-upload-progress:not([hidden]), #upload-progress:not([hidden]), " +
      "[aria-busy='true']"
    ));
  }

  function updateProcessingAttribute() {
    if (!preference.enabled) return;
    root.dataset.seasonalProcessing = processingIsActive() ? "active" : "idle";
  }

  function applyTheme() {
    updateControls();
    if (!preference.enabled) {
      delete root.dataset.seasonalTheme;
      delete root.dataset.seasonalMotion;
      delete root.dataset.seasonalPage;
      delete root.dataset.seasonalProcessing;
      if (decoration) decoration.hidden = true;
      if (status) status.textContent = "Monthly seasonal themes are off. The original DocuSync AI appearance is active.";
      return;
    }

    const theme = currentTheme();
    const animate = preference.animations && !reducedMotion?.matches;
    root.dataset.seasonalTheme = theme.id;
    root.dataset.seasonalMotion = animate ? "on" : "off";
    root.dataset.seasonalPage = document.hidden ? "hidden" : "visible";
    if (decoration) decoration.hidden = false;
    updateProcessingAttribute();
    if (status) {
      const mode = preference.theme === "automatic" ? "Automatic selection" : "Manual selection";
      status.textContent = `${mode}: ${theme.label}${animate ? ". Subtle animations are enabled." : ". Animations are off."}`;
    }
  }

  function updateFromControls() {
    preference = {
      enabled: Boolean(enabledControl?.checked),
      theme: themeControl?.value || preference.theme,
      animations: Boolean(animationsControl?.checked)
    };
    savePreference();
    applyTheme();
    scheduleMidnightUpdate();
  }

  function scheduleMidnightUpdate() {
    clearTimeout(midnightTimer);
    if (!preference.enabled || preference.theme !== "automatic") return;
    const now = new Date();
    const next = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1, 0, 0, 1);
    midnightTimer = setTimeout(() => {
      applyTheme();
      scheduleMidnightUpdate();
    }, Math.max(1000, next.getTime() - now.getTime()));
  }

  enabledControl?.addEventListener("change", updateFromControls);
  themeControl?.addEventListener("change", updateFromControls);
  animationsControl?.addEventListener("change", updateFromControls);
  window.addEventListener("storage", event => {
    if (event.key === STORAGE_KEY) {
      preference = readPreference();
      applyTheme();
      scheduleMidnightUpdate();
    }
  });
  window.addEventListener("focus", () => {
    if (preference.enabled && preference.theme === "automatic") applyTheme();
  });
  document.addEventListener("visibilitychange", () => {
    if (preference.enabled) {
      root.dataset.seasonalPage = document.hidden ? "hidden" : "visible";
      if (!document.hidden && preference.theme === "automatic") applyTheme();
    }
  });
  reducedMotion?.addEventListener?.("change", applyTheme);

  const processingObserver = new MutationObserver(updateProcessingAttribute);
  for (const selector of ["#paired-progress", "#home-pdf-progress", "#home-pptx-progress",
    "#upload-progress", "#bulk-upload-progress", "#bulk-jobs"]) {
    const target = document.querySelector(selector);
    if (target) processingObserver.observe(target, {
      subtree: true, childList: true, attributes: true, attributeFilter: ["hidden", "aria-busy"]
    });
  }

  applyTheme();
  scheduleMidnightUpdate();
})();
