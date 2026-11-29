# Bifrost v2.6.0: live behaviour tests (home lab, 2026-11-29/30)

Setup: Phase A home-lab dev gateway (Bifrost v2.6.0, OSS, one replica, `config.json` source of truth), one custom
provider `nvidia-hosted` (`base_provider_type: openai`, `allowed_requests`: chat completion, stream, list models)
fronting NVIDIA's hosted API. Models: `chat/glm` → `z-ai/glm-5.3-flash` (reasoning model) and `chat/nemotron` →
`nvidia/nemotron-3.5-lightning-30b-a3b` (reasoning model with a thinking switch). Each request was sent through Bifrost
and, where useful, the same request directly to NVIDIA. Keys were read in-process and never printed. Raw results were
kept outside the repo; this page is the distilled evidence. Docs/source research: `2026-11-29-bifrost-gateway-research.md`.

## Results

| # | Test | Through Bifrost | Direct to backend | Conclusion |
|---|---|---|---|---|
| 1 | Plain chat, both models | 200, correct answer | 200, same | OpenAI-compatible pass-through works |
| 2 | Reasoning in the response | `message.reasoning` + `reasoning_content` + `reasoning_details`; reasoning tokens in `usage.completion_tokens_details` | backend returns only `reasoning_content` | **Response side is normalised** (Bifrost adds the standard fields) |
| 3 | `reasoning_effort: low/high` (flat) and Bifrost `reasoning: {effort}` | forwarded: GLM same token counts as direct (setting any effort cut GLM's reasoning from ~24-39 to 8 tokens); Nemotron unaffected either way | same as Bifrost | **Effort is forwarded**; whether it does anything depends on the model |
| 4 | Bifrost `reasoning: {max_tokens: 64}` | accepted (200); no measurable effect on either model | n/a | budget-only reasoning is not forwarded to OpenAI-compatible backends (matches source reading) |
| 5 | `chat_template_kwargs: {enable_thinking: false}` (Nemotron's thinking switch) | **ignored: 225-284 reasoning tokens** | **honoured: 0 reasoning tokens, 4 completion tokens** | **Silently dropped by the gateway** |
| 6 | Same, wrapped in `extra_params` in the body | ignored (222 reasoning tokens) | n/a | not a pass-through mechanism |
| 7 | Same, with header `x-bf-passthrough-extra-params: true` | **honoured: no reasoning, 4 completion tokens** (repeated twice) | n/a | **The header is required** for model-specific parameters on a custom provider |
| 8 | Streaming (GLM) | deltas carry `reasoning`, `reasoning_content`, `reasoning_details` then `content`; ends `[DONE]` | n/a | reasoning streams in normalised fields |
| 9 | Tool calls (`tools`, `tool_choice: auto`), both models | well-formed `tool_calls`, `finish_reason: tool_calls` | n/a | tool calling passes through |
| 10 | `response_format: json_object` (Nemotron) | valid JSON content | n/a | JSON mode passes through |
| 11 | Anthropic-format client: `POST /anthropic/v1/messages` with `thinking` | 200, Anthropic-shaped reply (`type: message`, content blocks) from the GLM backend; no thinking block returned | n/a | **format translation works** even though the provider only allows chat completion; thinking not mapped back |
| 12 | OpenAI Responses API: `POST /v1/responses` | 200, Responses-shaped reply including a `reasoning` output item | n/a | Responses API works over a chat-completion backend |
| 13 | `GET /v1/models` | lists `nvidia-hosted/chat/glm`, `nvidia-hosted/chat/nemotron` | n/a | served names are `<provider>/<alias>` |
| 14 | Gateway overhead | Bifrost reports `latency == upstream_latency` (0 ms overhead) on 8 calls | n/a | not independently measurable here: hosted-API latency variance (2-50 s) dwarfs it |
| 15 | 34 **sequential** requests on a key limited to 28/min | 28 × 200, then 6 × 429 with the gateway marker `rate limit violated for vk` | n/a | **limit enforced exactly when requests are sequential** |
| 16 | 40 **concurrent** requests on the same key (twice) | 24-25 × 200, 15-16 × 429, **none from the gateway**: all 429s were the backend's (`provider API error (status 429)`, `is_bifrost_error: false`) | n/a | **the per-key limit does not hold under a concurrent burst**: all 40 reached the backend |

## What this means

- **Plug and play on the client side:** one OpenAI-compatible API (plus Anthropic and Responses formats) for every
  backend; reasoning comes back in standard fields; tools and JSON mode work.
- **Not plug and play per backend:** each backend is a provider entry; request types must be allowed; private-network
  access must be allowed for in-cluster models (Phase B); and **model-specific parameters (thinking switches) are
  silently dropped unless the client sends `x-bf-passthrough-extra-params: true`** (or the built-in `vllm` provider type
  is used, which forwards them; untested here).
- **Rate limits are fair-use controls, not overload protection.** Under a concurrent burst the gateway let every
  request through; protect GPU backends with NIM/vLLM-side concurrency limits and capacity, not with gateway limits alone.
- **Two kinds of 429.** Gateway limits carry the `rate limit violated for vk` message; backend limits come back as
  `provider API error (status 429)`. Both have `is_bifrost_error: false`. Clients and smoke tests must read the message.
