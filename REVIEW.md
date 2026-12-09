# Reviewing this repository

What a reviewer needs to know before reading a diff here. Read it with `CLAUDE.md`.

## What this is

A FastAPI service in front of one person's Gmail, reached by an LLM agent. Its purpose is to keep the text of received mail on this machine: callers get metadata, snippets and a local model's output. The service's Gmail calls go through `proxy_client.py` to the api-proxy, which blocks sending and gates trash behind a human prompt.

## What a change here can break

- **Message text leaving.** `GET /threads/{thread_id}/text` returns received mail as written, for a thread carrying a hand-applied label. A change to `thread_relay.py`, to the route, or a new route that returns message text, can release mail the owner did not mark. A refusal must return nothing from the thread, in the body and in the log.
- **Who may call.** `BearerAuthMiddleware` (`auth.py`) is default-deny in front of every route; the relay route adds a stricter rule. A per-route auth dependency, or a wider `AUTH_EXEMPT_PATHS`, is a finding.
- **Writes to the mailbox.** Label changes, trash and drafts. `resolve_label_id` refuses TRASH, SPAM and the hand-applied labels; a new way to add a label must go through it.
- **A deployment.** `deploy/enable_relay.py` edits two files and rebuilds one service on a real host. It must show its plan first, touch only the named service, and never leave the files edited without saying so.

## What counts as an interface

The routes and their response fields (`README.md` documents each; `tests/test_readme_documentation.py` checks the list), the environment variables, the log line formats (`auth:` and `relay:`; the rollout script reads the relay start-up line), and the rollout script's flags and exit codes.

## What reviewers tend to miss

- Text written by an outside sender is input to a language model. Ask what a sender can put where, not only what a caller can.
- Gmail keeps labels on messages, not threads, and decides threading itself.
- A test that looks for a canary string proves that string is absent, not that nothing leaked.
- The rollout tests run against a fake `docker compose`; what real Compose prints is not established by them.
- An absolute claim in the docs ("never", "only", "always") needs a test that demonstrates it.
