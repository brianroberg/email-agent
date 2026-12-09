# CLAUDE.md

This file provides guidance to Claude Code when working with this project.

## Project Overview

This is an email agent server - a privacy-focused FastAPI wrapper around the Gmail API. By default email bodies stay on the local machine and calling agents get metadata, snippets and the local model's output. The route made to return received mail as written is the label-gated thread relay (`GET /threads/{thread_id}/text`, off unless `EMAIL_AGENT_RELAY_LABEL_ID` is set); `GET /drafts/{draft_id}` returns a draft's own body, the search and draft-list routes return snippets, and `/ask-about` returns whatever the local model says about a message's first 3,000 characters.

The server communicates with Gmail through an API proxy that handles Google OAuth authentication and human-in-the-loop controls. The agent authenticates with the proxy using an API key.

## Development Workflow

Use red/green TDD whenever editing Python code:

1. **Red**: Write a failing test first that captures the desired behavior. Run it and confirm it fails for the expected reason.
2. **Green**: Write the minimal implementation that makes the test pass. Run the test suite and confirm it passes.
3. Refactor if needed, keeping tests green.

Do not add or change behavior in Python code before a failing test exists for that change. Behavior-preserving refactors (step 3) are the exception — no new test required, but the existing suite must stay green.

## Package Management

Use `uv` for package management. Dependencies are defined in `pyproject.toml`.

```bash
# Run the server (uv handles dependencies automatically)
uv run uvicorn email_server:app --port 8081

# Run tests (includes dev dependencies)
uv run --extra dev pytest tests/ -v

# Add a new dependency: edit pyproject.toml, then uv will install it on next run
```

## Running Tests

```bash
uv run --extra dev pytest tests/ -v
```

The test suite uses mocked proxy client and LLM responses - no credentials required.

## Project Structure

- `email_server.py` - Main FastAPI application with all endpoints
- `auth.py` - Bearer-token authentication: settings parsing, the allow/refuse decision, and the ASGI middleware that wraps the whole application
- `proxy_client.py` - Gmail API proxy client (handles proxy authentication and requests)
- `thread_relay.py` - The label-gated thread relay as pure functions: the setting, the thread id grammar, the label check, plain-text extraction, the untrusted-content notice
- `gmail_utils.py` - Gmail message parsing utilities (header extraction, body decoding)
- `message_builder.py` - RFC 2822 email construction for draft creation (base64url encoding for Gmail API)
- `.env.example` - Template for environment variables
- `deploy/enable_relay.py` - Rollout script for the relay setting in a Docker Compose deployment (dry run, one typed yes, rebuilds only this service); standard library only; the Dockerfile copies the top-level `*.py` files, which does not take it
- `tests/` - Test suite
  - `conftest.py` - Shared fixtures and sample data (an autouse fixture sets auth to `required` with one synthetic token; the `client` fixture sends it, `anonymous_client` does not)
  - `test_auth.py` - Settings parsing, the allow/refuse decision, the middleware on its own
  - `test_auth_enforcement.py` - The token requirement through the real application, including a walk over the app's own route list
  - `test_auth_startup.py` - Start-up refusal and messages, and the documented start command run on a loopback port
  - `test_thread_relay.py` - The relay decisions on their own (setting, label check, text extraction)
  - `test_thread_text_route.py` - `GET /threads/{thread_id}/text` through the real application: what is returned, every refusal, the token requirement in each mode
  - `test_enable_relay.py` - The rollout script against a fake `docker compose` and `git`
  - `test_email_server.py` - Endpoint and utility tests
  - `test_drafts.py` - Draft endpoint and message builder tests
  - `test_readme_documentation.py` - Verifies all endpoints are documented in README
- `pyproject.toml` - Project metadata and dependencies

## Key Design Decisions

1. **Privacy**: Email bodies are processed locally via the local LLM at `MLX_URL` (model `MLX_MODEL`). The calling agent only sees metadata and summaries.

2. **Proxy Architecture**: All Gmail API requests go through a proxy server that handles Google OAuth and human-in-the-loop controls. The agent no longer possesses a Google auth token.

3. **No agent loop**: The calling agent (Claude) makes all orchestration decisions.

4. **Structured endpoints**: Each operation has a dedicated endpoint rather than a single natural-language endpoint.

5. **Caller authentication in front of the app, default deny**: `BearerAuthMiddleware` (`auth.py`) wraps the whole application and checks `Authorization: Bearer <token>` before routing. The paths served without a token are listed in `AUTH_EXEMPT_PATHS` in `email_server.py` (`/health`). A new route needs nothing added to be protected; do not add per-route auth dependencies. `tests/test_auth_enforcement.py` walks `app.routes` and fails if any operation other than `GET /health` answers without a token. The walk fills path parameters with a placeholder, so it does not see an exempt entry for one concrete path such as `/drafts/r123`; `TestTheExemptList` in the same file pins `AUTH_EXEMPT_PATHS == {"/health"}` exactly, so widening the list means changing that test on purpose.

6. **The relay route returns received mail as written, and only for a labelled thread**: `GET /threads/{thread_id}/text` returns the text of received mail as written; the other routes return metadata, snippets, the local model's output, and (`GET /drafts/{draft_id}`) a draft's own body. It answers only for a thread on which at least one message that is not a draft and not in Spam or Trash carries the label whose Gmail id is in `EMAIL_AGENT_RELAY_LABEL_ID` (matched by id, never by name; a system label is not accepted as the setting), checked on the thread as fetched for that request. The mailbox owner applies the label by hand; the guarantee that a caller cannot add it is the proxy's (api-proxy #27); `resolve_label_id` also refuses it (`thread_relay.refuse_hand_applied_label`) as a second line once it is configured. A further hand-applied label with its own meaning gets its own setting through `thread_relay.load_label_setting(environ, NAME)` and joins `hand_applied_label_ids(...)` in `resolve_label_id`. The route reads the middleware's recorded `Decision` (`auth.DECISION_SCOPE_KEY`) and requires a valid token in every `EMAIL_AGENT_AUTH` mode: that is a stricter rule on top of the middleware, not a per-route replacement for it. Sender-written fields go inside `untrusted_content`. Do not add another route that returns message text without bringing the decision to Brian, and do not return any part of a thread on a refusal; `tests/test_thread_text_route.py` checks refusals with canary strings.

## API Endpoints

All endpoints except `GET /health` need `Authorization: Bearer <token>` in the default mode (see README "Authentication").

- `GET /health` - Health check (no token needed)
- `GET /labels` - List available Gmail labels with message counts
- `POST /search` - Search emails with structured filters (returns from_name, to/cc/bcc lists, thread_id, has_attachments, and RFC 2822 rfc822_message_id/in_reply_to/references for reply threading)
- `POST /summarize` - Summarize an email (uses local LLM)
- `POST /ask-about` - Ask a question about an email (uses local LLM)
- `POST /mark-read` - Mark email as read
- `POST /apply-label` - Apply a label to an email (rejects TRASH/SPAM — use /trash instead, which routes through the proxy's approval gate)
- `POST /archive` - Archive an email
- `POST /trash` - Move an email to Trash via the proxy's gated trash route (the sanctioned delete path). Waits up to 330 s by default for the operator's decision (`APPROVAL_GATE_TIMEOUT` in `proxy_client.py` = `PROXY_CONFIRMATION_TIMEOUT`, the proxy's approval window, plus 30 s); a decline at the gate returns `success: false` with an `Operation blocked:` error, not a 500 (any other proxy 403 — disabled key, blocked path — is still a 500)
- `POST /untrash` - Remove an email from Trash (gated the same way as `/trash`)
- `POST /batch-summarize` - Summarize multiple emails with triage info (detected_action, detected_deadline)
- `POST /bulk-actions` - Apply multiple operations to multiple emails (`mark_read`, `archive`, `trash`, `apply_label:NAME`; `trash` is one approval-gated proxy call per message, so N messages means N operator approvals; after the gate declines one — or its window expires — the remaining `trash` operations in the request are reported as not attempted while the ungated operations still run)
- `POST /drafts/create` - Create a new email draft from structured fields (reply drafts auto-attach to the original Gmail thread via `in_reply_to`/`references` resolution)
- `GET /drafts` - List all drafts with preview info
- `GET /drafts/{draft_id}` - Get full details of a specific draft
- `POST /drafts/{draft_id}/update` - Update an existing draft (preserves the draft's current thread by default; pass `thread_id` to move it or `attach_to_thread: false` to detach). Cross-checks the result's actual draft id against the request and reads the draft back (`format=raw`) to compare its stored Subject, To/Cc/Bcc and plain-text body with what was sent; a difference is a `draft content mismatch` warning, an unreadable/undecodable read-back a `could not verify` warning. Every warning is reported in `warnings` (and as a `(warning: ...)` note in `message`) on a `success: true` response — post-write checks never fail an update that landed (structurally: nothing after the write shares a `try` with the failure mapping). `id_changed` flags a reissued id.
- `DELETE /drafts/{draft_id}` - Delete a draft permanently
- `GET /threads/{thread_id}/text` - Return the text of every message in a thread, inside an `untrusted_content` envelope, only when the thread carries the relay label (`EMAIL_AGENT_RELAY_LABEL_ID`; unset = refuses everything). Needs a valid token in every auth mode. Refusals (`refusal` code, 4xx/5xx status) return nothing from the thread

## Environment Variables

Copy `.env.example` to `.env` and configure:

- `PROXY_API_KEY` - **Required**. API key for authenticating with the proxy server (format: `aproxy_<32-chars>`)
- `EMAIL_AGENT_API_KEYS` - Tokens for callers of this service: comma-separated `name:token` pairs (name 1-31 characters of letters, digits, `.`, `_`, `-`; token at least 32 printable ASCII characters with no `:`, so each entry has exactly one `:`; names are logged by design). Required in the default mode: with `EMAIL_AGENT_AUTH=required` and no tokens the service refuses to start
- `EMAIL_AGENT_AUTH` - `required` (default; 401 without a configured token), `optional` (requests without a token are served and logged as warnings; a wrong token is still 401), or `off` (no authentication; warns at start-up; `EMAIL_AGENT_API_KEYS` is not read, so a malformed list does not stop start-up)
- `EMAIL_AGENT_RELAY_LABEL_ID` - Gmail id (`Label_...`) of the label that releases a thread's text through `GET /threads/{thread_id}/text`. Unset (default): the route refuses everything. Not a user label id: the route refuses everything and an error is logged at start-up. Set it only after the proxy refuses to add that label
- `PROXY_URL` - URL of the proxy server (default: `http://host.docker.internal:8000`)
- `PROXY_CONFIRMATION_TIMEOUT` - The proxy's approval window in seconds (its `--confirmation-timeout`; `0` = it waits forever). Must match the proxy; gated calls wait this long plus 30 s (default: `300`)
- `MLX_URL` - Local LLM endpoint (default: `http://localhost:8080/v1/chat/completions`)
- `MLX_MODEL` - Model name (default: `qwen/qwen3-14b`)
- `LLM_MAX_TOKENS` - Token budget per LLM completion, reasoning + answer (default: `4096`)
- `LLM_BACKEND_NAME` - Product name of the server behind `MLX_URL`, used only in diagnostic/error text ("Cannot reach {name} at {MLX_URL} ..."). Set it to what is actually deployed, e.g. `Ollama` (default: `the model server`)

## Proxy Server

The email agent communicates with Gmail through the [api-proxy](https://github.com/brianroberg/api-proxy) server.

### Allowed Operations

- List and retrieve messages
- Retrieve a thread
- List and retrieve labels
- Modify message labels (add/remove)
- Trash/untrash messages
- Create, read, update, and delete drafts

### Blocked Operations

The proxy blocks these operations (returns 403):
- Sending email
- Sending drafts
- Importing/inserting messages

### Error Handling

The proxy returns standard HTTP status codes:
- `200` - Success
- `401` - Invalid or missing API key
- `403` - Operation blocked or confirmation rejected
- `5xx` - Backend errors

Errors are formatted as `{"error": "type", "message": "description"}`.
