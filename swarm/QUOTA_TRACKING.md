# Quota Tracking & EMA Forecasting

Forecast sampler: quota status and an EMA of exhaustion from history for Claude, Codex, and agy.

Babysit nudge pacing is a different EMA. It lives in `pane_worker.py` and is documented in `docs/quota.md`. `agent: antigravity` is paced and sampled as `agy`.

## Quick Start

### View Current Quota Status
```bash
python3 swarm/cli_quota.py status
```

Shows all quota windows with:
- Percentage remaining (color-coded: 🟢 >30%, 🟡 10-30%, 🔴 <10% or exhausted)
- Reset time for each quota

### View EMA Forecast
```bash
python3 swarm/cli_quota.py forecast
```

Shows:
- Current remaining % per quota
- EMA-based consumption rate (% per hour)
- Hours until exhaustion (ETA)
- Bottleneck quotas (already exhausted or will exhaust first)

### Sample Quotas (Record History)
```bash
python3 swarm/cli_quota.py sample
```

Polls all providers and records current quota state to history database at `~/.local/share/aiswarm/quota-history.db` (override: `$AISWARM_QUOTA_DB` or `--db`).

### Continuous Monitoring
```bash
python3 swarm/cli_quota.py watch [--interval SECONDS]
```

Monitors quotas continuously (default: 300s interval).

## How It Works

### 1. **All Quota Windows Tracked**

The system tracks distinct quota windows per provider:

| Provider | Windows | Reset Period |
|----------|---------|--------------|
| **Claude** | session, weekly | 5h session, 7d weekly |
| **Codex** | 5h, weekly | ~5h, ~7d |
| **Antigravity** | claude_gpt_5h, claude_gpt_weekly, gemini_5h, gemini_weekly | ~5h, ~7d |

### 2. **Remaining % Normalization**

The parser normalizes quota display formats to "% remaining" for consistency:

- **Claude**: Shows "% used" → inverted to "% remaining"
- **Codex**: Shows "% left" directly
- **Antigravity**: Shows "% used" for filled bar → inverted; explicit "% remaining" when available
- **Exhausted quotas** (e.g., "Quota available" with 100% bar) → normalized to 0% remaining

### 3. **EMA Consumption Rate Estimation**

Once historical samples are collected, the system computes:

```
consumption_rate = EMA(samples of % decrease per hour)
hours_until_exhausted = current_remaining / consumption_rate
```

- **EMA factor α = 0.30** — 30% weight on new sample, 70% on history (smooths volatility)
- Reads 24h of history from the history DB
- Handles irregular sampling intervals

### 4. **Bottleneck Identification**

Flags quotas as **CRITICAL** (worst-case) if:
- Already exhausted (0% remaining)
- Will exhaust in < 30 minutes before reset

Sorted by ETA to show which quota blocks you first.

## Integration Points

### Babysit Loop

Nudge pacing does not call this sampler. Record history with `make install-quota-timer` (systemd user timer `aiswarm-quota.timer`) or `aiswarm-quota sample`. `aiswarm quota surplus` reads the same DB (see `docs/quota.md`). Swarm config is `.aiswarm/config.yaml`.

### Status Line Integration
Read `/tmp/nudge-quota-forecast.json` in your tmux status line:

```json
{
  "claude": {"session": {"current_pct": 51.0, ...}, "weekly": {...}},
  "codex": {"5h": {...}, "weekly": {...}},
  "agy": {"gemini_weekly": {...}, "claude_gpt_five_hour": {...}, "argon_weekly": {...}}
}
```

agy reports three independent quota families: `gemini_*` (Flash, Pro), `claude_gpt_*`
(Opus, Sonnet, GPT-OSS) and `argon_*` (Gemini 4 Argon, separate on paid Pro plans, no
five-hour window). Percentages are *remaining* — the bars are labelled "Limit Remaining",
and "Quota available" means a full window. Babysit paces a pane from its own family only,
picked from the pane command, so an exhausted Argon window cannot slow a Flash pane.

### Alert System
Bottleneck quotas appear in `format_forecast_report()` and can trigger warnings.

## Files

- **`swarm/usage/quota_tracker.py`** — Core EMA forecasting logic
- **`swarm/cli_quota.py`** — CLI for status/forecast/sampling
- **`~/.local/share/aiswarm/quota-history.db`** — SQLite history database (override: `$AISWARM_QUOTA_DB` or `--db`)
- **`/tmp/nudge-quota-forecast.json`** — Latest forecast (JSON export)
- **`/tmp/nudge-usage-cache.json`** — Cached raw quota scrapes (TTL: 120s)

## Example Output

### Status
```
╭─ Current Quota Status ─────────────────────────────────
  CLAUDE
    🟢 session                         51.0% remaining  Resets: 10:49
    🟢 weekly                          86.0% remaining  Resets: 05:59

  CODEX
    🟢 5h                              98.0% remaining  Resets: 12:52
    🟢 weekly                          54.0% remaining  Resets: 12:14

  AGY
    🔴 claude_gpt_five hour             0.0% remaining  Resets: Exhausted
    🔴 claude_gpt_weekly                0.0% remaining  Resets: Exhausted
    🟢 gemini_five hour               100.0% remaining  Resets: unknown
    🟢 gemini_weekly                   67.0% remaining  Resets: 23:34
╰───────────────────────────────────────────────────────────
```

### Forecast (with Historical Data)
```
╭─ Quota Forecast (EMA-based) ─────────────────────────────

  AGY
    claude_gpt_weekly              45.0% remaining  2.15%/h        21.0h         ✓ OK
    gemini_five hour               80.0% remaining  3.50%/h        22.9h         ✓ OK

  🚨 BOTTLENECK QUOTAS (already exhausted):
    agy/claude_gpt_five hour: EXHAUSTED, resets in 1.0h
    agy/claude_gpt_weekly: EXHAUSTED, resets in 168.0h
```

## Configuration

Tweak EMA parameters in `quota_tracker.py`:

```python
EMA_ALPHA = 0.30        # Sensitivity to new samples (0–1)
```

- **Lower α** (e.g., 0.10) → smoother, less responsive
- **Higher α** (e.g., 0.50) → more responsive, noisier

## Future Enhancements

1. **Alerting** — Warn when quota ETA < reset time
2. **Dashboard** — HTTP endpoint to view forecasts
3. **Multi-machine Aggregation** — Combine quotas across multiple hosts
