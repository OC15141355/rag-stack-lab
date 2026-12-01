"""OpenAI-compatible mock upstream for load, scale and cardinality tests (stdlib only).

Fixed latency (MOCK_LATENCY_MS), deterministic token counts (prompt = ceil(chars/4), completion =
min(max_tokens, MOCK_COMPLETION_TOKENS)), non-streaming and streaming chat completions, /v1/models.
Requires `Authorization: Bearer $MOCK_UPSTREAM_KEY` (the key Bifrost holds for this provider).
"""
from __future__ import annotations

import hmac
import json
import math
import threading
import time
import uuid

import poclib

MODELS = ["mock/small", "mock/large", "mock/premium"]
METRICS = poclib.Metrics()
METRICS.declare("mock_requests_total", "counter", "Requests served by the mock upstream")


def prompt_tokens(messages) -> int:
    chars = 0
    for m in messages or []:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            chars += sum(len(p.get("text", "")) for p in c if isinstance(p, dict))
    return max(1, math.ceil(chars / 4))


def completion(body: dict, completion_tokens: int) -> dict:
    n_prompt = prompt_tokens(body.get("messages"))
    n_out = min(int(body.get("max_tokens") or completion_tokens), completion_tokens)
    return {"id": "chatcmpl-" + uuid.uuid4().hex[:16], "object": "chat.completion", "created": int(time.time()),
            "model": body.get("model", "mock"),
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": " ".join(["pong"] * max(1, n_out))}}],
            "usage": {"prompt_tokens": n_prompt, "completion_tokens": n_out, "total_tokens": n_prompt + n_out}}


class Handler(poclib.JsonHandler):
    key = ""
    latency = 0.05
    completion_tokens = 16

    def authorised(self) -> bool:
        got = self.headers.get("Authorization", "")
        return bool(self.key) and hmac.compare_digest(got.encode(), f"Bearer {self.key}".encode())

    def route(self, method, path, query, body):
        if path in ("/health", "/healthz"):
            return 200, {"status": "ok"}, "application/json"
        if path == "/metrics":
            return 200, METRICS.render(), "text/plain; version=0.0.4"
        if not self.authorised():
            return 401, {"error": {"message": "invalid upstream key", "type": "invalid_request_error"}}, "application/json"
        if method == "GET" and path == "/v1/models":
            return 200, {"object": "list", "data": [{"id": m, "object": "model", "owned_by": "mock"} for m in MODELS]}, "application/json"
        if method == "POST" and path == "/v1/chat/completions":
            req = json.loads(body or b"{}")
            METRICS.inc("mock_requests_total", model=str(req.get("model", "")))
            time.sleep(self.latency)
            resp = completion(req, self.completion_tokens)
            if req.get("stream"):
                return 200, self.sse(resp), "text/event-stream"
            return 200, resp, "application/json"
        return 404, {"error": {"message": "not found"}}, "application/json"

    @staticmethod
    def sse(resp: dict) -> bytes:
        base = {k: resp[k] for k in ("id", "created", "model")}
        text = resp["choices"][0]["message"]["content"]
        chunks = [{**base, "object": "chat.completion.chunk",
                   "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": None}]},
                  {**base, "object": "chat.completion.chunk",
                   "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}], "usage": resp["usage"]}]
        return ("".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n").encode()


def main():
    Handler.key = poclib.env("MOCK_UPSTREAM_KEY", required=True)
    Handler.latency = int(poclib.env("MOCK_LATENCY_MS", "50")) / 1000.0
    Handler.completion_tokens = int(poclib.env("MOCK_COMPLETION_TOKENS", "16"))
    port = int(poclib.env("PORT", "8080"))
    poclib.serve(Handler, port)
    poclib.log("mock_upstream_started", port=port, latency_ms=int(Handler.latency * 1000))
    threading.Event().wait()


if __name__ == "__main__":
    main()
