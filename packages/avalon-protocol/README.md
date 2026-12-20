# avalon-protocol

**License:** Apache-2.0 (Stage 0 standalone package — zero AGPL / `desk.*` dependencies)

Pure Python standard-library library for bidirectional LLM API wire translation and SSE streaming codecs across four protocols:

- **OpenAI Chat Completions** (`chat`)
- **Anthropic Messages** (`messages`)
- **OpenAI Responses** (`responses`)
- **Google Gemini GenerateContent** (`gemini`)

## Features

- Request & response translation via a canonical intermediate representation (`translate_request`, `response_for`)
- Foreign thinking / cryptographic signature stripping across failover boundaries (`strip_foreign_thinking_signatures`)
- Legal SSE frame encoding for all four protocols (`sse`, `event`)
- Incremental SSE token usage, TTFT, and TPS extraction with bounded line buffers (`StreamUsageTracker`, `extract_usage_from_response`)

## Usage

```python
from avalon_protocol import translate_request, response_for, sse, StreamUsageTracker

anth_req = translate_request(
    "chat",
    "messages",
    {"model": "claude-sonnet-4", "messages": [{"role": "user", "content": "Hello"}], "max_tokens": 256},
)
```
