"""Central, overridable settings. Override with --config file.json or DOCUSYNC_<NAME> env vars."""
from __future__ import annotations
import json, os
from dataclasses import dataclass, asdict, fields
from pathlib import Path


@dataclass
class Settings:
    # --- schema -------------------------------------------------------------
    schema_profile: str = "brief"          # brief | example | sample (engineering-style hierarchy)
    lang_format: str = "iso"               # "iso" (en, de ...) | "name" (english, german ...)
    emit_kind: bool = True                 # kind= attribute (bonus marks in the brief)
    emit_bbox: bool = False                # debug: data-bbox on blocks
    # --- diagnostics / OCR -----------------------------------------------------
    ocr_enabled: bool = True
    ocr_backend: str = "automatic"         # automatic | glm-ocr | paddleocr-vl | paddleocr | tesseract
    ocr_language: str = ""                 # document OCR preference: auto, en, ar, or ar-en
    ocr_retry_pages: tuple[int, ...] = ()    # internal: target a bounded retry at source-review pages
    ocr_automatic_primary: str = "glm-ocr"
    ocr_automatic_secondary: str = "paddleocr-vl"
    ocr_automatic_tertiary: str = "paddleocr"  # empty disables the third attempt
    glm_ocr_url: str = "http://127.0.0.1:11434"
    glm_ocr_model: str = "glm-ocr:q8_0"
    glm_ocr_timeout_s: int = 300
    glm_ocr_keep_alive: str = "30m"
    glm_ocr_retries: int = 0
    glm_ocr_max_edge: int = 1800
    glm_ocr_adaptive_resolution: bool = True
    glm_ocr_adaptive_min_edge: int = 1200
    glm_ocr_adaptive_mid_edge: int = 1500
    glm_ocr_tokens: int = 4096
    formula_glm_on_other_engines: bool = False
    formula_pix2tex_checkpoint: str = ""  # pre-provisioned local model weights, optional independent OCR
    formula_pix2tex_python: str = ""      # optional separate environment for pix2tex
    paddle_vl_url: str = "http://127.0.0.1:11434"  # legacy setting retained for stored jobs; native PaddleX does not use Ollama
    paddle_vl_model: str = "PaddleOCR-VL-0.9B"
    paddle_vl_pipeline_version: str = "v1"
    paddle_vl_model_source: str = "bos"
    paddle_vl_device: str = "cpu"
    paddle_vl_timeout_s: int = 300            # hard per-page limit for the isolated native PaddleX worker
    paddle_vl_keep_alive: str = "0"          # legacy Ollama setting retained for stored jobs
    paddle_ocr_timeout_s: int = 90
    paddle_ocr_det_limit: int = 0         # override detector max side; 0 keeps the model route default
    paddle_det_model_dir: str = ""
    paddle_rec_model_dir: str = ""
    paddle_ocr_lang: str = ""              # override the language inferred from native text
    paddle_ocr_unknown_lang: str = "en"   # default for image-only pages without language evidence
    pp_structure_v3_enabled: bool = True   # targeted CPU recovery; requires pre-provisioned PaddleX weights
    pp_structure_timeout_s: int = 360      # isolated page worker; no downloads and hard deadline
    pp_structure_max_pages_per_document: int = 3
    pp_structure_render_dpi: int = 170
    pp_structure_min_confidence: float = 92.0
    pp_structure_min_agreement: float = 0.82
    workspace_workers: int = 1
    ocr_min_chars: int = 2
    ocr_max_chars: int = 42000
    ocr_min_native_ratio: float = 0.30
    ocr_max_repeat_ratio: float = 0.30
    ocr_max_corruption_ratio: float = 0.03
    ocr_min_paddle_confidence: float = 0.45
    ocr_min_fallback_similarity: float = 0.80
    ocr_automatic_tesseract_enabled: bool = True
    ocr_automatic_tesseract_min_confidence: float = 98.0
    ocr_dpi: int = 200                     # render DPI for OCR (CPU friendly)
    ocr_arabic_dpi: int = 300
    ocr_dpi_fast: int = 150                # used once the time budget is under pressure
    ocr_preprocessing: str = "original"   # original | auto | digital | scan | arabic | table | small-text
    ocr_preprocess_orientation: bool = False
    ocr_preprocess_threshold: bool = False
    glm_ocr_layout_recovery: bool = False  # corroborate one uncertain text region
    ocr_psm: int = 3
    compare_suspicious: bool = True        # OCR suspicious pages and pick the more reliable text
    native_ctrl_ratio_corrupt: float = 0.04
    native_pua_ratio_suspicious: float = 0.01
    native_unmapped_compare_max_ratio: float = 0.005  # preserve mostly valid text layers with only a few unmapped glyphs
    native_min_chars: int = 25             # fewer chars than this on an image page => treated as scanned
    native_mixed_max_chars: int = 180
    native_mixed_min_image_coverage: float = 0.50
    native_vs_ocr_min_similarity: float = 0.55
    tesseract_cmd: str = ""                # optional explicit path (Windows: C:\Program Files\Tesseract-OCR\tesseract.exe)
    tessdata_dir: str = ""
    ocr_timeout_s: int = 120
    # --- layout -----------------------------------------------------------------
    header_band: float = 0.075             # top/bottom fraction of page considered header/footer band
    heading_ratio: float = 1.12
    figure_min_pt: float = 48.0
    doclayout_enabled: bool = True           # DocLayout-YOLO layout detector
    doclayout_python: str = ".venv-doclayout/Scripts/python.exe" if os.name == "nt" else ".venv-doclayout/bin/python"
    doclayout_repo: str = "third_party/DocLayout-YOLO-release-v2"
    doclayout_checkpoint: str = "models/layout/universal/DocLayout-YOLO-universal.pt"
    doclayout_timeout_s: int = 120
    doclayout_image_size: int = 1024
    doclayout_confidence: float = 0.25
    docling_enabled: bool = False            # optional layout enrichment; off for YOLO-only layout
    docling_artifacts: str = ""
    docling_python: str = ""
    docling_timeout_s: int = 40
    # --- runtime ------------------------------------------------------------------
    workers: int = 0                       # 0 = auto
    time_budget_s: int = 6600              # 110 min safety margin below the 2h hard limit
    use_cache: bool = False
    audit_private_responses: bool = False   # local-only, excluded from API and export archives
    cache_dir: str = ".docusync_cache"
    resume: bool = False
    # --- amendment -----------------------------------------------------------------
    amend_min_match: float = 82.0          # evidence alignment score needed to auto-correct a paragraph
    amend_review_match: float = 60.0
    amend_reorder: bool = False           # retained for existing settings files
    amend_nonlatin_auto: bool = False      # auto-apply non-number corrections in Arabic/CJK/Hangul text (default: review only)
    amend_use_notes: bool = True          # use source page notes as search hints
    amend_render_validation: bool = True  # local LibreOffice render of the saved deck
    amend_ai_review: bool = False        # opt-in local advisory review of unresolved source matches
    amend_embedding_model: str = ""     # optional installed Ollama embedding model
    # --- optional version comparison assistance ---------------------------------
    ollama_enabled: bool = True
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen3:4b"
    ollama_timeout_s: int = 300
    ollama_keep_alive: str = "30m"
    ollama_startup_enabled: bool = True
    ollama_startup_mode: str = "sequential"
    ollama_startup_timeout: int = 300
    ollama_model_timeout: int = 300

    ollama_startup_keep_alive: str = "30m"
    ollama_startup_reserve_mb: int = 1536
    ollama_executable: str = ""
    # --- naming ----------------------------------------------------------------------
    pptx_suffix_rule: str = "auto"         # auto | amendment_out | transformed_QA
    # Phase 2 publication paths are snapshotted into each new job. The user-editable
    # root config.json remains the source of truth for jobs submitted afterwards.
    phase2_output_path: str = ""
    phase2_images_path: str = ""
    phase2_config_sha256: str = ""
    phase2_config_error: str = ""

    def __post_init__(self):
        if self.ocr_preprocessing not in {"original", "auto", "digital", "scan", "arabic", "table", "small-text"}:
            raise ValueError(f"Unknown OCR preprocessing profile: {self.ocr_preprocessing}")
        if self.paddle_ocr_det_limit and not 640 <= self.paddle_ocr_det_limit <= 3072:
            raise ValueError("PaddleOCR detector side limit must be 0 or between 640 and 3072.")
        if str(self.paddle_vl_model).casefold() == "mediaibase/paddleocr-vl:0.9b":
            self.paddle_vl_model = "PaddleOCR-VL-0.9B"
            self.paddle_vl_pipeline_version = "v1"
        # Keep model timeouts configurable but finite, including local config overrides.
        for name, maximum in (("glm_ocr_timeout_s", 900), ("paddle_vl_timeout_s", 900),
                              ("pp_structure_timeout_s", 900),
                              ("paddle_ocr_timeout_s", 900), ("ocr_timeout_s", 600)):
            try:
                setattr(self, name, max(1, min(int(getattr(self, name)), maximum)))
            except (TypeError, ValueError):
                setattr(self, name, 120)
        try:
            self.pp_structure_max_pages_per_document = max(0, min(20, int(self.pp_structure_max_pages_per_document)))
        except (TypeError, ValueError):
            self.pp_structure_max_pages_per_document = 3
        try:
            self.pp_structure_render_dpi = max(72, min(300, int(self.pp_structure_render_dpi)))
        except (TypeError, ValueError):
            self.pp_structure_render_dpi = 170
        for name, default, lower, upper in (
                ("pp_structure_min_confidence", 92.0, 0.0, 100.0),
                ("pp_structure_min_agreement", .82, 0.0, 1.0)):
            try:
                value = float(getattr(self, name))
                setattr(self, name, max(lower, min(upper, value)) if value == value else default)
            except (TypeError, ValueError):
                setattr(self, name, default)

    @classmethod
    def load(cls, path: str | None = None, *, env_file: Path | None = None,
             default_schema_profile: str | None = None, **overrides) -> "Settings":
        s = cls()
        configured_schema_profile = False
        if path:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("The DocuSync JSON configuration must be an object.")
            configured_schema_profile = "schema_profile" in data
            for k, v in data.items():
                if hasattr(s, k):
                    setattr(s, k, v)
        env_values = {}
        env_file = env_file if env_file is not None else Path(__file__).resolve().parents[2] / ".env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    key, equals, value = line.partition("=")
                    if not equals:
                        raise ValueError(f"Invalid setting in {env_file.name}: expected NAME=value.")
                    value = value.strip()
                    env_values[key.strip()] = value[1:-1] if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'} else value
        aliases = (
            ("OLLAMA_BASE_URL", ("glm_ocr_url", "ollama_url"), str),
            ("OLLAMA_TIMEOUT", ("glm_ocr_timeout_s", "ollama_timeout_s"), int),
            ("OLLAMA_KEEP_ALIVE", ("glm_ocr_keep_alive", "ollama_keep_alive"), str),
            ("GLM_OCR_MODEL", ("glm_ocr_model",), str),
            ("PADDLE_VL_MODEL", ("paddle_vl_model",), str),
            ("QWEN_MODEL", ("ollama_model",), str),
            ("OLLAMA_STARTUP_ENABLED", ("ollama_startup_enabled",), lambda value: value.casefold() in {"1", "true", "yes"}),
            ("OLLAMA_STARTUP_MODE", ("ollama_startup_mode",), str),
            ("OLLAMA_STARTUP_TIMEOUT", ("ollama_startup_timeout",), int),
            ("OLLAMA_MODEL_TIMEOUT", ("ollama_model_timeout",), int),
            ("OLLAMA_EXECUTABLE", ("ollama_executable",), str),
        )
        for source in (env_values, os.environ):
            configured_schema_profile |= "DOCUSYNC_SCHEMA_PROFILE" in source
            for f in fields(s):
                env = source.get("DOCUSYNC_" + f.name.upper())
                if env is not None:
                    cur = getattr(s, f.name)
                    setattr(s, f.name, env.lower() in ("1", "true", "yes") if isinstance(cur, bool) else type(cur)(env))
            for name, targets, convert in aliases:
                if name in source:
                    for target in targets:
                        setattr(s, target, convert(source[name]))
            if "OLLAMA_KEEP_ALIVE" in source:
                s.ollama_startup_keep_alive = source["OLLAMA_KEEP_ALIVE"]
        if default_schema_profile and not configured_schema_profile:
            s.schema_profile = default_schema_profile
        for k, v in overrides.items():
            if v is not None and hasattr(s, k):
                setattr(s, k, v)
        s.__post_init__()
        return s

    def to_dict(self) -> dict:
        return asdict(self)
