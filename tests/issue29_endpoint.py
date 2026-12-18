"""Native CLI with an in-process, loopback-only model fixture."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Endpoint(BaseHTTPRequestHandler):
    calls = 0

    def log_message(self, *args):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path != '/v1/chat/completions':
            self.send_error(404)
            return
        Endpoint.calls += 1
        message = {"role": "assistant", "content": "LOCAL_OK"}
        stream = data.get("stream")
        def response(chunk, finish):
            return {"id": "local", "object": "chat.completion.chunk" if stream else "chat.completion",
                    "created": 1234567890, "model": "fixture",
                    "choices": [{"index": 0, "delta" if stream else "message": chunk,
                                 "finish_reason": finish}]}
        if stream:
            body = ''.join("data: " + json.dumps(obj) + "\n\n" for obj in
                           [response(message, None), response({}, "stop")]) + "data: [DONE]\n\n"
        else:
            body = json.dumps(response(message, "stop"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
        self.send_header("Content-Length", str(len(body.encode())))
        self.end_headers()
        self.wfile.write(body.encode())


def fixture():
    server = ThreadingHTTPServer(('127.0.0.1', 0), Endpoint)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = {"enabled_providers": ["local"], "model": "local/fixture", "provider": {
        "local": {"npm": "@ai-sdk/openai-compatible", "name": "Local",
                  "options": {"baseURL": f"http://127.0.0.1:{server.server_port}/v1"},
                  "models": {"fixture": {"name": "fixture"}}}}}
    return server, json.dumps(config)
