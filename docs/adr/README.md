# Architecture Decision Records

Short records of the design choices behind QuizWeaver's larger features. Each one says what was
decided, why, and which options were rejected, so the reasoning survives after the code changes.

| ADR | Title | Status |
|-----|-------|--------|
| [0001](0001-privacy-guard.md) | Deterministic privacy guard on every outbound request | Accepted |
| [0002](0002-model-gateway.md) | Policy-routed model gateway on LiteLLM | Accepted |
| [0003](0003-service-layer.md) | One service layer for the web UI, CLI, REST API and MCP server | Accepted |
| [0004](0004-context-builder.md) | Context Builder: visible, editable, saved context packs | Accepted |
| [0005](0005-evaluation-harness.md) | Evaluation harness: deterministic first, critic second | Accepted |
| [0006](0006-public-api.md) | Versioned REST API and Python SDK over the service layer | Accepted |
| [0007](0007-mcp-server.md) | MCP server as a thin adapter over the service layer | Accepted |
| [0008](0008-optional-oauth.md) | Optional OAuth sign-in with Google and Microsoft | Accepted |
| [0009](0009-research-export.md) | Aggregate-only research export with minimum group size and complementary suppression | Accepted |
| [0010](0010-model-lab.md) | Model Lab: the same context pack on two or three routes side by side | Accepted |
| [0011](0011-modernize-tooling.md) | Modern tooling: ruff, mypy on the core modules, uv with hashed locks | Accepted |
| [0012](0012-tts-privacy.md) | Cloud text-to-speech is opt-in and passes the privacy guard | Accepted |

New ADRs copy the shape of 0001: Context, Decision, Options rejected, Consequences.
