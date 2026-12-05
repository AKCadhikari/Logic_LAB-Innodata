"""Transport and model discovery for the local Ollama installation."""
from __future__ import annotations

import json
from threading import Lock
from time import monotonic
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from utils import execution_audit as audit


class OllamaError(RuntimeError):
    def __init__(self, message: str, status: str = "invalid"):
        super().__init__(message)
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_inference = Lock()


def _direct_json(endpoint, path: str, payload: dict | None, timeout: float) -> dict:
    request = Request(
        f"http://{endpoint.netloc}{path}",
        data=json.dumps(payload).encode("utf-8") if payload is not None else None,
        headers={"Content-Type": "application/json"},
    )
    opener = build_opener(ProxyHandler({}), NoRedirect())
    with opener.open(request, timeout=max(.01, timeout)) as response:
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise OllamaError("Ollama returned an oversized model-residency response.")
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as error:
        raise OllamaError("Ollama returned invalid model-residency data.") from error
    if not isinstance(value, dict) or value.get("error"):
        raise OllamaError("Ollama rejected a model-residency request.")
    return value


def _release_models_locked(endpoint, *, keep: str | None, timeout: float) -> list[str]:
    """Unload locally resident models except ``keep`` while inference is serialized."""
    try:
        inventory = _direct_json(endpoint, "/api/ps", None, min(timeout, 10))
    except (OllamaError, OSError, URLError, HTTPError, TimeoutError):
        # A failed inventory check must fail closed: the caller cannot guarantee
        # the single-resident-model policy without knowing what is loaded.
        raise OllamaError("Could not verify loaded Ollama models before inference.", "unavailable")
    models = inventory.get("models")
    if not isinstance(models, list):
        raise OllamaError("Ollama returned an invalid loaded-model list.")
    release = []
    for item in models:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not name or name == keep:
            continue
        try:
            _direct_json(endpoint, "/api/generate", {"model": name, "prompt": "", "keep_alive": 0,
                                                       "stream": False},
                         min(timeout, 30))
        except (OllamaError, OSError, URLError, HTTPError, TimeoutError) as error:
            raise OllamaError(f"Could not release inactive local model {name}.", "unavailable") from error
        release.append(name)
    return release


def release_models(url: str, *, keep: str | None = None, timeout: float = 5) -> list[str]:
    """Release inactive local models, optionally retaining one named model."""
    endpoint = local_endpoint(url)
    if not _inference.acquire(timeout=max(.01, timeout)):
        raise OllamaError("Timed out waiting to release unused Ollama model memory.", "timeout")
    try:
        return _release_models_locked(endpoint, keep=keep, timeout=timeout)
    finally:
        _inference.release()


def local_endpoint(url: str):
    try:
        if not isinstance(url, str):
            raise ValueError
        endpoint = urlsplit(url)
        port = endpoint.port
    except ValueError as error:
        raise OllamaError("Configure a loopback HTTP endpoint for Ollama.", "unavailable") from error
    if (endpoint.scheme != "http" or endpoint.hostname not in {"127.0.0.1", "::1", "localhost"}
            or endpoint.username is not None or endpoint.password is not None
            or endpoint.path not in {"", "/"} or endpoint.query or endpoint.fragment or port == 0):
        raise OllamaError("Configure a loopback HTTP endpoint for Ollama.", "unavailable")
    return endpoint


def request_json(url: str, path: str, payload: dict | None, timeout: int, *, detailed: bool = False,
                 progress: Callable[[str], None] | None = None) -> dict:
    endpoint = local_endpoint(url)
    request = Request(f"http://{endpoint.netloc}{path}",
                      data=json.dumps(payload).encode() if payload is not None else None,
                      headers={"Content-Type": "application/json"})
    opener = build_opener(ProxyHandler({}), NoRedirect())
    limit = 1024 * 1024
    event = audit.active.get() if payload is not None else None

    def fetch(total_timeout):
        if event is not None:
            event.update(request_status="attempted", endpoint=f"http://{endpoint.netloc}{path}")
        deadline = monotonic() + max(0.01, total_timeout)
        streaming = bool(payload and payload.get("stream"))
        raw_parts = []
        stream_buffer = bytearray()
        raw_size = 0
        response_parts = []
        last_stream_event = {}
        last_progress_chars = 0
        last_progress_at = monotonic()

        def consume_line(line):
            nonlocal last_stream_event, last_progress_chars, last_progress_at
            try:
                item = json.loads(line)
            except (TypeError, ValueError) as error:
                raise ValueError("Ollama returned invalid streaming output.") from error
            if not isinstance(item, dict):
                raise ValueError("Ollama returned invalid streaming output.")
            if isinstance(item.get("error"), str):
                raise OllamaError("Ollama inference failed.", "error")
            message = item.get("message")
            piece = item.get("response") or (message.get("content") if isinstance(message, dict) else "")
            if isinstance(piece, str) and piece:
                response_parts.append(piece)
            last_stream_event = item
            partial = "".join(response_parts)
            if (progress and partial and
                    (len(partial) - last_progress_chars >= 48 or monotonic() - last_progress_at >= 0.25)):
                progress(partial[-1200:])
                last_progress_chars, last_progress_at = len(partial), monotonic()

        with opener.open(request, timeout=max(0.01, total_timeout)) as response:
            if event is not None:
                event.update(http_status=response.status)
            read = getattr(response, "read1", response.read)
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("Ollama inference exceeded its total time limit.")
                sock = getattr(getattr(getattr(response, "fp", None), "raw", None), "_sock", None)
                if sock is not None:
                    sock.settimeout(remaining)
                chunk = read(min(65536, limit + 1 - raw_size))
                if not chunk:
                    break
                raw_parts.append(chunk)
                raw_size += len(chunk)
                if raw_size > limit:
                    raise ValueError("Ollama returned an oversized response.")
                if streaming:
                    stream_buffer.extend(chunk)
                    while b"\n" in stream_buffer:
                        line, _, rest = stream_buffer.partition(b"\n")
                        stream_buffer[:] = rest
                        if line.strip():
                            consume_line(line)
            if streaming and stream_buffer.strip():
                consume_line(bytes(stream_buffer))
        raw = b"".join(raw_parts)
        if event is not None:
            event.update(request_status="sent")
        if not streaming:
            return raw, None
        if not last_stream_event.get("done"):
            raise OllamaError("Ollama ended the streamed inference before completion.", "error")
        partial = "".join(response_parts)
        if progress and partial and len(partial) != last_progress_chars:
            progress(partial[-1200:])
        return raw, {**last_stream_event, "response": partial}

    try:
        if payload is None:
            raw, data = fetch(timeout)
        else:
            started = monotonic()
            if not _inference.acquire(timeout=max(0, timeout)):
                raise TimeoutError("Ollama inference queue timed out.")
            try:
                remaining = timeout - (monotonic() - started)
                if remaining <= 0:
                    raise TimeoutError("Ollama inference queue timed out.")
                model = payload.get("model") if isinstance(payload, dict) else None
                released = _release_models_locked(endpoint, keep=model if isinstance(model, str) else None,
                                                  timeout=remaining)
                if released and event is not None:
                    event["released_inactive_models"] = released
                raw, data = fetch(remaining)
            finally:
                _inference.release()
    except HTTPError as error:
        if event is not None:
            event.update(request_status="sent", http_status=error.code, response_status="http_error")
        hints = {404: " Check that the configured model is installed.", 500: " Check the Ollama server log."}
        status = "unavailable" if error.code in {404, 503} else "error"
        reason = ""
        if detailed or event is not None:
            try:
                body = error.read(4097)
                if event is not None and len(body) <= 4096:
                    event["response_sha256"] = audit.digest(body)
                if detailed:
                    value = json.loads(body)
                    if isinstance(value, dict) and isinstance(value.get("error"), str):
                        reason = " " + " ".join(value["error"].split())[:600]
            except (ValueError, OSError):
                pass
        raise OllamaError(f"Ollama returned HTTP {error.code}.{reason or hints.get(error.code, '')}", status) from error
    except (TimeoutError, URLError, OSError) as error:
        if isinstance(error, TimeoutError) or isinstance(getattr(error, "reason", None), TimeoutError):
            raise OllamaError("Ollama inference timed out." if payload is not None
                              else "Ollama connection timed out.", "timeout") from error
        raise OllamaError("Ollama is unreachable. Start the local Ollama server.", "unavailable") from error
    except ValueError as error:
        raise OllamaError("Ollama returned invalid or oversized output.") from error
    try:
        if event is not None:
            event.update(response_status="received", response_sha256=audit.digest(raw))
        if len(raw) > limit:
            raise ValueError
        if data is None:
            data = json.loads(raw)
        if not isinstance(data, dict) or data.get("error"):
            raise ValueError
    except ValueError as error:
        if event is not None:
            event["response_status"] = "invalid"
        raise OllamaError("Ollama returned an invalid or oversized response.") from error
    if (payload is not None and path == "/api/generate"
            and not isinstance(data.get("response"), str)
            and not (isinstance(data.get("message"), dict)
                     and isinstance(data["message"].get("content"), str))):
        if event is not None:
            event["response_status"] = "failed"
        raise OllamaError("Ollama did not return an inference response.", "error")
    if event is not None:
        message = data.get("message")
        returned_text = data.get("response") or (message.get("content") if isinstance(message, dict) else None)
        audit.response(event, data, raw=raw, executed=bool(
            data.get("model") and (data.get("eval_count", 0) or data.get("prompt_eval_count", 0) or returned_text)))
        event.update(returned_model=data.get("model"), model_done=data.get("done"),
                     performance={key: data[key] for key in audit.METRICS if key in data})
    return data


def model_info(model: str, models: list, *, capability: str | None = None) -> dict:
    target = tagged_model(model)
    match = next((item for item in models if isinstance(item, dict) and item.get("name") == target
                  and not item.get("remote_host") and not item.get("remote_model")
                  and not target.casefold().endswith((":cloud", "-cloud"))), None)
    reason = None
    if not match:
        reason = f"Local Ollama model {model} is not installed."
    elif capability and "capabilities" in match and capability not in (match["capabilities"] or []):
        reason = f"Ollama model {model} does not support {capability}."
    return {"ready": reason is None, "model": model, "digest": match.get("digest") if match else None,
            "reason": reason}


def tagged_model(name: str) -> str:
    return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"


def installed_models(data: dict) -> list:
    models = data.get("models")
    if not isinstance(models, list):
        raise OllamaError("Ollama returned an invalid model list.")
    return models
