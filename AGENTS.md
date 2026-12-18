# Working on Finchvox

Instructions for AI coding agents (and humans) changing this repository. Finchvox is open-source observability for LiveKit voice agents, running on your own machine: a Python server (FastAPI on one HTTP(S) listener, with uploads under `/ingest`) and a no-build-step web UI in `ui/`. Start with [README.md](README.md). See [Architecture](docs/ARCHITECTURE.md) for how a call gets from the agent to replay.

## How to work

- Define what counts as done from the user's request. Make the smallest change that meets it, then stop. Report unrelated findings separately; don't fix them silently.
- Prefer removing a workaround over adding another layer. Check official docs or the installed source before building something the framework may already provide.
- Delete code only when it's in scope and you've checked for uses outside ordinary call sites, such as exported SDK functions or framework callbacks.
- Say what was verified, what wasn't, and what failed. Commit or push only when explicitly asked for that action.

## Focus: LiveKit first

- New features target LiveKit Agents. Pipecat is maintenance-only: fix regressions, don't add Pipecat-only features, and keep its code separate.
- Put platform-specific span interpretation in the [adapters](src/finchvox/adapters/). Shared conversation, metrics, and UI code use the common `_normalized` fields. Server-side upload handling and matching stay in the collector.
- Keep the [synthetic Pipecat session test](tests/test_pipecat_session.py) in the standard suite. If shared code breaks an existing Pipecat workflow, fix the regression rather than weakening the test.
  Before a release or a merge from upstream, also run the real Pipecat SDK checks in the [development guide](docs/DEVELOPMENT.md#tests).

## Setup and checks

- Use `uv`, never `pip`: `uv sync --extra livekit --extra dev`.
- For plain Markdown-only documentation changes, verify added or changed links and run `git diff --check`. Skip the Python suite and Ruff.
- Prefer a focused failing test first for behaviour changes. If the problem only shows up in a browser or a running integration, reproduce it there first and add automated coverage where it can catch the problem.
- Run focused tests while working and the [full Python suite and Ruff](docs/DEVELOPMENT.md#tests) when the code change is ready. Let pytest manage its temporary folders.
- Verify the behaviour on the surface that changed. For example, check recording uploads through the collector and replay timing in the browser with a synthetic call. Rebuild Docker only if testing the container. Syntax-check changed JavaScript and check affected layouts at phone, tablet, and desktop widths.

## Code conventions

- Keep HTTP routes thin; put application logic in the module that owns it.
- Use span and attribute names from the supported LiveKit SDK. The minimum version is in [`pyproject.toml`](pyproject.toml).
- Report observability failures where Finchvox hooks into a live call or its shutdown. Don't let those failures interrupt the agent.
- Use the module's existing logger. Use `logger.exception()` when logging a caught exception, not for ordinary error messages.

## UI conventions

- The app UI has no build step and no CDN. `ui/css/local-utilities.css` is hand-written: a utility class used in HTML must be defined there.
- Theme colours are CSS variables in `ui/css/app.css`; font sizes use `calc(<px> * var(--text-scale))`.
- Icons come from `ui/images/icons.svg` (`<svg class="icon"><use href="/images/icons.svg#play"/></svg>`), not text symbols.
- Text shown with `x-text` must be plain text, never HTML.
- Account pages (sign-in, Team, connect, timing access) are Jinja2 templates in `src/finchvox/templates/` with autoescape on. Don't build HTML in Python strings.

## Privacy

Sessions contain transcripts, tool payloads and audio. Never commit real session data: use synthetic sessions for tests, fixtures and screenshots. Accounts and permissions are always on; there is no login-free mode. Keep the listener bound to `127.0.0.1` by default; network access requires `access.origin` and HTTPS. Every exposed operation needs an explicit permission check, including writes and uploads (each upload needs a per-deployment upload credential).

## Docs

- `docs-site/` owns user-facing setup, operations, and reference material. `docs/` holds contributor and release guidance, architecture, developer notes, and the product direction.
- Use [Product Direction](docs/PRODUCT_DIRECTION.md) for what Finchvox is for, the principles it keeps, features deferred on purpose, and ideas set aside. Keep it about direction, not progress: no release status, schedules or dates. When a deferred feature is built, remove it there and document it where it now lives.
- Start with an existing page and add or reorganize a named section. Create a new Markdown page only for a broad, durable topic that serves several distinct use cases and has a clear place in the documentation. Link directly to the relevant section so it stays easy to find.
- Use [Developer Notes](docs/DEVELOPER_NOTES.md) for reusable engineering findings, investigation lessons, and tool or integration quirks without a better home. Organize by topic, link to evidence where it can be shared, and keep private trial records and call data out of the repository.
- Before adding a developer note, check for an entry on the same topic. Update it in place when new evidence changes the conclusion, merge duplicates, and remove stale details. Keep older results only when they explain a decision or serve as a useful baseline; label them as historical and link to the evidence instead of copying the full report.
- Update `CHANGELOG.md` and the relevant user guide for every user-visible change.
- Update [Architecture](docs/ARCHITECTURE.md) if a change makes its data flow or boundaries inaccurate. Describe what the code does today, not planned work.
- Keep docs true to the code: when you change behaviour, search the docs for the old behaviour.
- Write plainly: short sections, explain each technical term the first time it appears, and give one concrete example.
