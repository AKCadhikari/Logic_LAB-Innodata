# DocuSync AI on Apple Silicon

Target configuration is an Apple Silicon MacBook Pro with 24 GB unified memory, macOS 26.5 and Python 3.11. The CPU layout worker and local inference routes were exercised on Windows. Run the verification steps on the target Mac before treating macOS as verified.

## Core workspace

Run from a private checkout in a native arm64 terminal. If Homebrew is available, install Python, Git LFS and Tesseract. Add the LibreOffice cask for slide rendering. Confirm `tesseract --list-langs` exposes `eng ara jpn kor ces slk deu nld ita fra osd` for the previously exercised evaluation languages. [Homebrew Tesseract language packs](https://formulae.brew.sh/formula/tesseract-lang) · [LibreOffice cask](https://formulae.brew.sh/cask/libreoffice)

```sh
uname -m
brew install python@3.11 git-lfs tesseract tesseract-lang
brew install --cask libreoffice
tesseract --list-langs
soffice --version
git lfs install
git lfs pull --include='models/layout/universal/DocLayout-YOLO-universal.pt'
git submodule update --init -- third_party/DocLayout-YOLO-release-v2
shasum -a 256 models/layout/universal/DocLayout-YOLO-universal.pt
python3.11 -m venv .venv
.venv/bin/python -m pip install -r project/requirements.txt
.venv/bin/python -m pip check
python3.11 -m venv .venv-doclayout
.venv-doclayout/bin/python -m pip install ./third_party/DocLayout-YOLO-release-v2
.venv-doclayout/bin/python -m pip check
```

If this checkout contains copied Windows environments, use a fresh checkout or choose separate interpreter paths before creating macOS environments. The layout checkpoint should hash to `5fc093f0b75c9dff30d78d87530dccaae21e64ad91f6b1091da2b9551062cf37`. Keep one local copy of each approved model. The layout checkpoint is about 120 MB. The Windows Ollama inventory reported about 1.8 GB for GLM-OCR q8 and 2.5 GB for optional Qwen. Native PaddleOCR-VL v1 and its layout weights use about 2.13 GB on disk before other assets and temporary files, and the Windows worker peaked around 8.55 GiB RSS in this verification.

## CPU layout and optional inference

- DocLayout-YOLO uses `.venv-doclayout/bin/python` on macOS and explicitly requests CPU. A successful detector run must report its class map and produce valid page-point bounding boxes on a real PDF. A positive MPS test only verifies the PyTorch backend. [Apple PyTorch verification](https://developer.apple.com/metal/pytorch/)
- Install and start the native Ollama app only for OCR or advisory work that needs it. Verify `ollama list` before pulling any model. Pull `glm-ocr:q8_0` if that selected tag is missing. Provision `qwen3:4b` only when advisory review is needed. Use one active document job initially so models and rendering fit in memory. [Ollama macOS setup](https://docs.ollama.com/macos)
- Keep the optional Paddle dependencies separate while checking wheel availability with arm64 Python 3.11. A separate test environment can exercise the upstream Apple Silicon PaddleOCR-VL tutorial, which describes CPU Paddle and an optional MLX service. DocuSync's current v1 worker expects local v1 assets and has no MLX-service adapter. Evaluate 1.8 independently before wiring it into the application. [PaddleOCR Apple Silicon guide](https://www.paddleocr.ai/main/en/version3.x/pipeline_usage/PaddleOCR-VL-Apple-Silicon.html)
- The native runtime, CPU layout and Tesseract can run without Ollama. Set `DOCUSYNC_OLLAMA_STARTUP_ENABLED=false` for a smoke check without model preparation. Choose a real scan to exercise Tesseract and a born-digital PDF to verify the native route.

```sh
.venv-doclayout/bin/python -c 'import torch; print(torch.__version__, torch.backends.mps.is_available())'
DOCUSYNC_OLLAMA_STARTUP_ENABLED=false .venv/bin/python -B project/startup.py start --no-browser
curl --fail http://127.0.0.1:8765/api/health
.venv/bin/python -B project/main.py --input /path/to/approved/pdfs --output /path/to/a/new/output \
  --workers 1 --profile sample --ocr-backend tesseract --skip-pptx
.venv/bin/python -B project/startup.py stop
```

Verify the XML validation report, the per-page layout states and the execution audit. For an end-to-end test, upload an approved PDF/PPTX pair, open the source and review views, then download and open the generated ZIP. Record versions, actual readiness errors and stage times. Leave CPU selected if MPS is unavailable or unverified.
