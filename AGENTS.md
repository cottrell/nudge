# Agent Development Guidelines

Agents commit their own work in this repo.

## Shape

- Toolbox for claude, codex, copilot, gemini, grok, vibe, qwen, antigravity, aider in tmux.
- `monitor.c` → `monitor-bin`. Only monitor. No extra deps.
- Shell: `attach.sh`, `tmux-send`.
- Python package: `swarm/`. Workers `session_worker.py` and `pane_worker.py` stay at the repo root.
- Tests: `make test`.

## State

- Do not keep project state in chat memory.
- Keep it in backlog tasks or project memory files.
- Re-read those and run `aiswarm this` when you need swarm paths.
- Babysit sends `/clear` only when `clear_every` is set. Weight profiles set it. Default is 0.
- After `/clear`, babysit re-sends `long_prompt`.

## Monitor

- Any pane output is `working`. Quiet timeout → `idle`.
- One exception: a grok OSC title of exactly `grok` goes `idle` immediately. A leftover task title stays `working` until the quiet timeout.
- Do not add more agent UI patterns unless that design changes.
- State changes: C first, then `test_monitor.py`, then help text.

## Commit when

- New agent support, monitor or shell fixes, tests, capture fixtures, docs.

## Docs

- README is the short entry. Long notes live in `docs/`.
- Monitor state: `docs/monitor.md`, then `monitor.c`.
- Workflow, config, presence, tasks, quota: the matching file under `docs/`.
- Peers: `docs/similar-projects.md`.

## Workflow

- Read `README.md`, `docs/monitor.md`, and `monitor.c` before state changes.
- `make test` before commit.

<!-- BACKLOG.MD GUIDELINES START -->
<!-- backlog.md-instructions-version: 1.51.0 -->
<CRITICAL_INSTRUCTION>

## Backlog.md Workflow

This project uses Backlog.md for task and project management.

**When you are dealing with backlog tasks, run `backlog instructions overview` before answering or taking action. Re-read it only if you have not read it yet in the current conversation.**

Use the overview to decide whether to search, read, create, or update Backlog tasks.

Before task lifecycle actions, read the matching detailed guide:
- `backlog instructions task-creation` before creating or splitting tasks
- `backlog instructions task-execution` before planning, changing status or assignee, adding a plan or implementation notes, or implementing task work
- `backlog instructions task-finalization` before checking acceptance criteria, writing final summaries, or moving tasks to terminal statuses

Use `backlog <command> --help` before running unfamiliar commands. Help shows options, fields, and examples.

Do not edit Backlog task, draft, document, decision, or milestone markdown files directly. Use the `backlog` CLI so metadata, relationships, and history stay consistent.

</CRITICAL_INSTRUCTION>
<!-- BACKLOG.MD GUIDELINES END -->

<!-- AISWARM/NUDGE GUIDELINES START -->
## Swarm
- CLI: `aiswarm` (runtime: `/tmp/nudge-swarm/nudge/runtime.json`, config: `.aiswarm/config.yaml`, paths: `aiswarm this`).
- Only when working in an active swarm: read `aiswarm instructions overview` first (skip in non-swarm sessions).
- Never raw `tmux send-keys`; use `aiswarm send` / `aiswarm capture` / `aiswarm wait`.
<!-- AISWARM/NUDGE GUIDELINES END -->
