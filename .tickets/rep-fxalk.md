---
id: rep-fxalk
status: closed
deps: []
links: []
created: 2026-12-13T02:36:09Z
type: feature
priority: 2
assignee: Stavros Korokithakis
---
# Replace LiteLLM with the Anthropic SDK

ready for implementation

Objective: main.py calls Anthropic directly through the official anthropic Python SDK instead of LiteLLM. LiteLLM is removed entirely.

Scope: main.py (generate_ai_response, startup banner), pyproject.toml, uv.lock (via uv), README.md, config.json.example.

Behaviour:
- Remove litellm dependency, add anthropic. Update uv.lock with uv.
- Build an anthropic.Anthropic client with api_key=CONFIG['llm_api_key'] passed explicitly; pass base_url only when llm_base_url is non-empty.
- client.messages.create(model=CONFIG['model'], max_tokens=16000, system=<existing system prompt>, messages=[user prompt]).
- reasoning_effort (default 'medium'): when truthy, send thinking={'type': 'adaptive'} and output_config={'effort': value}. When null/falsy, send neither. Pass the value through unvalidated.
- Reply body = concatenation of the text blocks in response.content; ignore thinking blocks.
- Errors propagate as today (existing retry + ntfy logic unchanged).

Docs: README and config.json.example: model is now a plain Anthropic model ID (e.g. claude-opus-4-6), no 'anthropic/' prefix; state clearly this is a breaking change from LiteLLM strings. Remove LiteLLM mentions. reasoning_effort accepts low/medium/high/xhigh/max or null. llm_base_url points at an Anthropic-compatible endpoint.

Non-goals: other providers, streaming, prompt caching, configurable max_tokens, prompt text changes, accepting/stripping the old 'anthropic/' prefix.

## Design

max_tokens 16000: thinking tokens count toward it, and the SDK refuses non-streaming requests with very large max_tokens. Base URL env fallback (ANTHROPIC_BASE_URL) when llm_base_url is empty is accepted; not worth guarding.

