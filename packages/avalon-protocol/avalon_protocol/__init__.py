# SPDX-License-Identifier: Apache-2.0
"""Standalone Apache-2.0 LLM 4-protocol translation and SSE codec package."""

from .protocol import (
    REASONS,
    StreamUsageTracker,
    Unsupported,
    canonical_to_chat,
    canonical_to_gemini,
    canonical_to_messages,
    canonical_to_responses,
    chat_to_canonical,
    event,
    extract_usage_from_response,
    gemini_to_canonical,
    messages_to_canonical,
    response_for,
    responses_to_canonical,
    sse,
    strip_foreign_thinking_signatures,
    to_anthropic,
    to_openai,
    translate_request,
)

__version__ = "0.1.0"

__all__ = [
    "REASONS",
    "StreamUsageTracker",
    "Unsupported",
    "__version__",
    "canonical_to_chat",
    "canonical_to_gemini",
    "canonical_to_messages",
    "canonical_to_responses",
    "chat_to_canonical",
    "event",
    "extract_usage_from_response",
    "gemini_to_canonical",
    "messages_to_canonical",
    "response_for",
    "responses_to_canonical",
    "sse",
    "strip_foreign_thinking_signatures",
    "to_anthropic",
    "to_openai",
    "translate_request",
]
