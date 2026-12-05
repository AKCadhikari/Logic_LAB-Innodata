import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from utils import ollama


def test_inference_unloads_other_resident_models_and_release_clears_last():
    resident = {"glm-ocr:q8_0", "qwen3:4b"}
    unloaded = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"models": [{"name": name} for name in resident]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if payload.get("keep_alive") in {0, "0"}:
                resident.discard(payload["model"])
                unloaded.append(payload["model"])
                body = b'{"done":true}'
            else:
                resident.add(payload["model"])
                body = b'{"model":"glm-ocr:q8_0","done":true,"response":"recovered"}'
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            result = ollama.request_json(url, "/api/generate",
                                         {"model": "glm-ocr:q8_0", "prompt": "Read the page",
                                          "keep_alive": "30m"}, 3)
            assert result["response"] == "recovered"
            assert resident == {"glm-ocr:q8_0"}
            assert "qwen3:4b" in unloaded
            assert ollama.release_models(url) == ["glm-ocr:q8_0"]
            assert not resident
        finally:
            server.shutdown()
            thread.join()
