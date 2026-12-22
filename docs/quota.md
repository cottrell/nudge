# Babysit quota pacing

When `babysit.enabled: true` and `agent` is `claude`, `codex`, or `agy`, the babysitter samples remaining quota every `quota_probe_secs` seconds (default 300) and uses an exponential moving average (EMA) to pace nudge intervals so quota is spread until the provider reset. YAML `agent: antigravity` is paced as `agy`. agy has three separate quota families (gemini, claude_gpt, argon); a pane is paced by the family its model belongs to, not by the lowest of all three.

This EMA paces nudges. Exhaustion forecasts from sampled history are a different EMA. See `swarm/QUOTA_TRACKING.md`.

- After each nudge the babysitter measures how much quota was consumed (`C = pct_before - pct_after`)
- EMA tracks the mean (`μ`) and variance (`σ`) of consumption per nudge
- Nudge interval: `τ = (time_to_reset × (μ + k_var × σ)) / (quota_remaining × safety)`
- For the first `ema_warmup` nudges the fixed `interval_secs` is used while the EMA warms up
- The quota cache is pre-warmed in a background thread so probes never block the main loop

YAML knobs (all optional, defaults shown):

```yaml
babysit:
  quota_probe_secs: 300   # how often to sample quota
  ema_alpha: 0.30         # smoothing factor (higher = reacts faster)
  ema_safety: 0.92        # target fraction of quota (leaves ~8% buffer)
  ema_k_var: 0.0          # variance weight; raise to 0.5–1.0 for conservative pacing
  ema_warmup: 3           # nudges before EMA replaces fixed interval
  ema_min_wait: 30        # hard floor (seconds)
  ema_max_wait: 1200      # hard ceiling (seconds)
```

The EMA is noisy when multiple swarms share the same provider quota. Each instance estimates its own consumption rate. Overestimation biases toward slower nudging, which is the safer direction when quota is shared.

# Surplus mode: weekly quota rot (TASK-95)

Problem: weekly quota expires unspent while panes sit idle. The short window (claude `session`, codex `5h`, agy `<family>_five_hour`) caps weekly burn per window, so there is a point of no return well before the weekly reset.

`aiswarm quota surplus [provider ...] [--json]` reports per provider (agy: per family):

- `weekly_left`: weekly % remaining.
- `k`: weekly pts burned per full short window. Learned from `~/.local/share/aiswarm/quota-history.db` (last 21 days): samples grouped by (short reset, weekly reset), resets bucketed to 15 min (agy resets drift); windows whose session dropped >= 30 pts count; `k = 100 * sum(d weekly) / sum(d session)`. Needs 2 windows, else `--default-k` (12.5, claude Dec 2026).
- `ceiling_now`: weekly pts still burnable before reset. Rate model: at most one full short window (5h) per 5h. Current window = `k * min(headroom, time left / 5h)`; later windows `k` each, the last pro rata.
- `ceiling_lead`: same, if work only starts after `--lead` hours (default 5).
- `deadline`: latest start time where `util * ceiling` still covers `weekly_left`.
- `state`: `LOST` if `weekly_left > ceiling_now`; `RISK` if `weekly_left > util * ceiling_lead` (`--util` 0.75 = fraction of the ceiling a real swarm burns); else `OK`. No short window (grok, agy argon) is never LOST. No weekly reset time, or missing short-window telemetry (codex, agy gemini/claude_gpt) = `UNKNOWN`. Claude omits `session` between windows, so a missing claude session counts as an unstarted full window.

Exit code 3 if any RISK/LOST. Replaying Dec 4-10 claude history (`fixtures/quota_claude_2026-12-04_10.csv`, `test_surplus.py`): RISK Dec 9 08:10, LOST Dec 10 05:16.

Caveat: providers sometimes reset earlier than displayed (seen after hitting a limit). An early short-window reset adds capacity, so RISK errs early (safe). An early weekly reset would make RISK late; `lead_h` and `util` are the slack.

## Wake-up

`session_worker.py` calls `swarm/surplus_wake.py` every `poll_secs`. For each pane whose provider (agy: model family) is RISK/LOST, and that is monitor-idle, has no pending log message, and holds no tasks assignment, it sends one surplus prompt per `cooldown_secs`. Panes whose short window is at 0% are not woken (they cannot work until it resets). Filler lookup runs first; idle, pending and tasks-assignment checks are re-read right before each send. Each woken pane gets a different unassigned To Do `filler` task that passes the dispatcher's `after:` and dependency gates (it must self-assign first), else one item from `surplus.filler` (default: tests, review recent commits, doc drift, dead code, graphify). Items rotate, and a pane never gets the same one twice in a row. Runs even when babysit and tasks are off.

Probes run in a thread so the pane loop never blocks. Optional alert hook: set `surplus.alert_command` in `~/.config/aiswarm/config.yaml` (user-wide, overridden by repo `.aiswarm/config.yaml`) or `$AISWARM_ALERT_CMD` (e.g. `notify-send {title} {message}` or a custom script; `AISWARM_ALERT_TITLE` and `AISWARM_ALERT_MESSAGE` are also passed in env). Unset by default (no-op). Fires at most once per provider/family per weekly cycle (RISK and LOST are one episode), deduped across swarms by files in `~/.local/share/aiswarm/surplus/`.

```yaml
surplus:            # top-level, all optional (merges ~/.config/aiswarm/config.yaml -> .aiswarm/config.yaml -> .aiswarm/config.local.yaml)
  enabled: false    # opt-in per repo/host via gitignored .aiswarm/config.local.yaml (avoids multi-host collisions on main)
  poll_secs: 600
  cooldown_secs: 1800
  lead_h: 5
  util: 0.75
  ping: true
  alert_command: null  # e.g. "notify-send {title} {message}" (string or argv list)
  empty_queue_alert_cooldown_secs: 43200  # 12h per provider/family; resets on task claim
  ttl: 1800            # quota cache TTL for probes
  filler: ["..."]      # replaces the built-in idle-work list; read on every wake, no restart needed
  min_burnable: 2      # no wake when fewer weekly pts than this are still burnable
  providers:           # optional per-provider (or provider/family) reset overrides
    codex:
      early_reset_buffer_h: 72           # subtract from advertised weekly reset (for providers that reset early)
      banked_resets:                     # one-time manual Full Resets in your account inventory
        - expires_at: "2026-12-26T06:02Z"
    agy:
      early_reset_buffer_h: 24
```

`aiswarm quota surplus` (and `aiswarm quota` / `aiswarm-quota status`) automatically loads `surplus` from `~/.config/aiswarm/config.yaml` (respects `$XDG_CONFIG_HOME` / `$AISWARM_USER_CONFIG`) merged with `.aiswarm/config.yaml` and gitignored `.aiswarm/config.local.yaml` (deep-merging `providers`).

- **`early_reset_buffer_h`**: subtracts N hours from the provider's advertised weekly reset (useful when a provider routinely resets earlier than its UI timestamp). If the buffer pushes the effective reset past `now` while the advertised reset is still in the future, `ceiling_now` is `0` (`LOST`, not `UNKNOWN`).
- **`banked_resets`**: records one-time manual resets you hold (e.g. Codex `/usage` → `2. Redeem Reset`; do not automate navigating that menu to avoid accidental redemption). `expires_at` accepts UTC ISO-8601, epoch seconds, or omit/0 for no expiry. Because redeeming a Full Reset starts a new rolling 7-day clock, waiting until the expiry date pushes your *next* normal weekly reset back day-for-day. Any unexpired entry in `banked_resets` therefore immediately marks the provider `RISK` (`burn ASAP to redeem`) while `weekly_left > 0`, tripping external gates (exit `3`) and `dynamic_babysit` priority so you can burn down to ~0% and redeem early. Remove the entry once redeemed; if forgotten, it auto-expires after `expires_at`.
- **`reset_before`** (optional): synthetic earlier weekly reset timestamp if you want to pace toward a specific cutoff without a banked reset (ignored once in the past).

## External quota gates

External gate scripts can call `aiswarm quota surplus <agent>` (exit code `3` when RISK/LOST, or `--json`) to relax reserve floors near reset. Per-provider `early_reset_buffer_h`, `banked_resets`, and `reset_before` overrides apply automatically to those calls.

## Empty-queue surplus alert (TASK-98)

When `tasks` is enabled for a swarm (alongside `surplus.enabled: true`, `surplus.ping: true`, and `alert_command` or `$AISWARM_ALERT_CMD`) and `list_candidate_tasks` returns 0 ready tasks while a provider/family is in `RISK`/`LOST` and at least one `tasks.enabled` pane for that provider is idle, `surplus_wake` fires `surplus.alert_command` with an in-memory rate limit (`empty_queue_alert_cooldown_secs`, default `43200` = 12h per provider/family, resetting once a task is claimed). The message includes remaining %, hours to reset, and count of Backlog.md `To Do` tasks labeled `auto-proposed` waiting to be promoted.

## Dynamic babysit target selection (TASK-98)

For periodic slow-kick / scout jobs that shouldn't be hard-pinned to one provider, configure top-level `dynamic_babysit` (a dict or list of dicts; optional `name` per job) in the repo's `.aiswarm/config.yaml`:

```yaml
dynamic_babysit:
  enabled: true
  interval_secs: 7200
  categories: [light]          # optional; filter panes by category
  fallback_pane: "0.8"         # optional; used if all eligible panes are gated (only checks idle/not-busy/not-pending)
  clear_before: true           # default true: send /clear before prompt
  gate_cmd: "quota-gate"       # optional; runs `<gate_cmd> <agent>` (normalized, e.g. agy; exit 0 = ALLOW)
  prompt_file: ".aiswarm/prompts/scout.md"  # or inline `prompt: "..."`
```

`session_worker.py` evaluates `dynamic_babysit` on the `surplus.poll_secs` cadence (default 600s, even if `surplus.enabled: false`; `last_run` is in-memory). It picks whichever idle, non-busy pane with `monitor: true`, `comms: true`, and `tasks.enabled: true` (excluding interactive panes) has the highest quota surplus—ranking active `banked_resets`, `reset_before` overrides, and `RISK`/`LOST` states first—and sends `/clear` before the prompt.
