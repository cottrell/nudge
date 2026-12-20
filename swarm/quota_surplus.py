"""Quota rot detection: will weekly quota expire unspent?

The short window (5h session) caps how much weekly quota can burn per window.
k = weekly pts burned per full short window, learned from history.
ceiling(t) = weekly pts still burnable if work starts at time t.
States: LOST if weekly_left > ceiling(now); RISK if weekly_left > util * ceiling(now + lead); else OK.
"""
from __future__ import annotations

import os
import sqlite3
import time
from dataclasses import dataclass, asdict, field
from datetime import datetime, timezone
from pathlib import Path

try:
    from .common import QUOTA_AGENT_MAP, QUOTA_DB, get_cached_provider_usage
except ImportError:
    from common import QUOTA_AGENT_MAP, QUOTA_DB, get_cached_provider_usage

# weekly label -> short label, per provider. agy has one pair per model family.
PAIRS = {
    "claude": [("weekly", "session")],
    "codex": [("weekly", "5h")],
    "agy": [],  # built from labels: <family>_weekly + <family>_five_hour
    "grok": [("weekly", None)],
}
DEFAULT_K = 12.5          # weekly pts per full short window (claude, measured Dec 2026)
DEFAULT_WINDOW_H = 5.0
MIN_GROUP_SESSION_DROP = 30.0
MIN_GROUPS = 2
LEARN_DAYS = 21


@dataclass
class ProviderOverride:
    early_reset_buffer_h: float = 0.0
    reset_before: int = 0  # epoch seconds; 0 = unset
    banked_resets: tuple[int, ...] = ()  # expiry epochs (0 = no expiry)


@dataclass
class Knobs:
    lead_h: float = 5.0
    util: float = 0.75
    default_k: float = DEFAULT_K
    providers: dict[str, ProviderOverride] = field(default_factory=dict)


def parse_reset_before(val) -> int:
    """Parse an epoch int/float or ISO-8601 date/datetime string into UTC epoch seconds (0 if unset/invalid)."""
    if val is None or val == "":
        return 0
    if isinstance(val, (int, float)):
        return int(val) if val > 0 else 0
    s = str(val).strip()
    if not s:
        return 0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return 0


def _user_config_path() -> Path:
    if os.environ.get("AISWARM_USER_CONFIG"):
        return Path(os.environ["AISWARM_USER_CONFIG"]).expanduser()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return xdg / "aiswarm" / "config.yaml"


def load_surplus_config(repo_cfg_path: Path | str | None = None) -> dict:
    """Load and merge top-level `surplus` config from user config then repo config."""
    out: dict = {}
    providers: dict[str, dict] = {}
    try:
        import yaml
    except Exception:
        return out
    paths: list[Path] = [_user_config_path()]
    if repo_cfg_path is not None:
        rp = Path(repo_cfg_path)
        paths.append(rp)
        paths.append(rp.parent / "config.local.yaml")
    else:
        cwd_cfg = Path.cwd() / ".aiswarm" / "config.yaml"
        if cwd_cfg.exists():
            paths.append(cwd_cfg)
        cwd_local = Path.cwd() / ".aiswarm" / "config.local.yaml"
        if cwd_local.exists():
            paths.append(cwd_local)
    for p in paths:
        if not p.exists():
            continue
        try:
            raw = yaml.safe_load(p.read_text()) or {}
        except Exception:
            continue
        sec = raw.get("surplus")
        if not isinstance(sec, dict):
            continue
        for k, v in sec.items():
            if k == "providers" and isinstance(v, dict):
                for prov, pcfg in v.items():
                    if isinstance(pcfg, dict):
                        key = QUOTA_AGENT_MAP.get(str(prov), str(prov))
                        merged = dict(providers.get(key, {}))
                        merged.update(pcfg)
                        providers[key] = merged
            else:
                out[k] = v
    if providers:
        out["providers"] = providers
    return out


def _parse_banked_resets(val) -> tuple[int, ...]:
    if not isinstance(val, list):
        return ()
    out: list[int] = []
    for item in val:
        raw = item.get("expires_at") if isinstance(item, dict) else item
        if raw is None or raw == "" or raw == 0:
            out.append(0)
        else:
            ts = parse_reset_before(raw)
            if ts > 0:
                out.append(ts)
    return tuple(out)


def knobs_from_config(cfg: dict | None = None, *, lead_h: float | None = None,
                      util: float | None = None, default_k: float | None = None) -> Knobs:
    cfg = cfg if cfg is not None else load_surplus_config()
    provs: dict[str, ProviderOverride] = {}
    raw_provs = cfg.get("providers")
    if isinstance(raw_provs, dict):
        for name, pcfg in raw_provs.items():
            if not isinstance(pcfg, dict):
                continue
            buf = float(pcfg.get("early_reset_buffer_h") or 0.0)
            rb = parse_reset_before(pcfg.get("reset_before"))
            br = _parse_banked_resets(pcfg.get("banked_resets"))
            if buf > 0 or rb > 0 or br:
                provs[str(name)] = ProviderOverride(
                    early_reset_buffer_h=max(0.0, buf), reset_before=rb, banked_resets=br,
                )
    return Knobs(
        lead_h=float(lead_h if lead_h is not None else cfg.get("lead_h", Knobs.lead_h)),
        util=float(util if util is not None else cfg.get("util", Knobs.util)),
        default_k=float(default_k if default_k is not None else cfg.get("default_k", DEFAULT_K)),
        providers=provs,
    )


@dataclass
class Surplus:
    provider: str
    family: str
    state: str
    weekly_left: float
    ceiling_now: float | None
    ceiling_lead: float | None
    k: float | None
    k_source: str
    window_h: float
    hours_to_reset: float
    deadline_ts: int
    weekly_reset_ts: int
    notes: list[str] = field(default_factory=list)
    short_pct: float | None = None
    short_reset_ts: int = 0

    @property
    def display_name(self) -> str:
        return self.provider if self.family == self.provider else f"{self.provider}/{self.family}"

    def short_window_exhausted(self, now: float) -> bool:
        return self.short_pct is not None and self.short_pct <= 0 and (not self.short_reset_ts or self.short_reset_ts > now)

    def to_dict(self) -> dict:
        d = asdict(self)
        for key in ("ceiling_now", "ceiling_lead", "k", "weekly_left", "hours_to_reset"):
            if isinstance(d[key], float):
                d[key] = round(d[key], 2)
        return d


RESET_BUCKET = 900  # agy resets are relative ("in 4h 59m") and drift between samples


def learn_k(rows: list[tuple[int, str, float, int]], weekly: str, short: str,
            now: float | None = None) -> tuple[float | None, int]:
    """rows: (sampled_at, label, pct_remaining, reset_ts). Returns (k, groups_used).

    Groups paired samples by (short reset_ts, weekly reset_ts) so each group is one short window.
    Only groups whose session dropped >= MIN_GROUP_SESSION_DROP count (weekly rounding noise).
    """
    now = now if now is not None else time.time()
    by_ts: dict[int, dict[str, tuple[float, int]]] = {}
    for ts, label, pct, reset_ts in rows:
        if ts < now - LEARN_DAYS * 86400 or ts > now:
            continue
        if label in (weekly, short):
            r = int(reset_ts or 0)
            by_ts.setdefault(ts, {})[label] = (float(pct), round(r / RESET_BUCKET) if r > 0 else 0)
    groups: dict[tuple[int, int], list[tuple[int, float, float]]] = {}
    for ts in sorted(by_ts):
        d = by_ts[ts]
        if weekly not in d or short not in d:
            continue
        (w, wr), (s, sr) = d[weekly], d[short]
        if sr <= 0 or wr <= 0:
            continue
        groups.setdefault((sr, wr), []).append((ts, s, w))
    ds_sum = dw_sum = 0.0
    used = 0
    for pts in groups.values():
        ds = pts[0][1] - min(p[1] for p in pts)
        dw = pts[0][2] - min(p[2] for p in pts)
        if ds >= MIN_GROUP_SESSION_DROP:
            ds_sum += ds
            dw_sum += max(0.0, dw)
            used += 1
    k = 100.0 * dw_sum / ds_sum if used >= MIN_GROUPS and ds_sum > 0 else None
    return k, used


def ceiling(at: float, k: float, window_h: float, short_pct: float, short_reset: int,
            weekly_reset: int) -> float:
    """Weekly pts burnable from time `at` until weekly reset.

    Rate model: at most one full short window of burn per window_h. The current window gives
    min(headroom, time left in it); later windows count fully, the last one pro rata.
    """
    if at >= weekly_reset:
        return 0.0
    w = window_h * 3600.0
    total = 0.0
    if short_reset > at:
        start = min(short_reset, weekly_reset)
        total += k * min(short_pct / 100.0, (start - at) / w)
    else:
        start = at
    total += k * max(0.0, weekly_reset - start) / w
    return total


def evaluate(provider: str, family: str, weekly_pct: float, weekly_reset: int,
             short_pct: float | None, short_reset: int, k: float | None, k_source: str,
             window_h: float, knobs: Knobs, now: float | None = None) -> Surplus:
    now = now if now is not None else time.time()
    advertised_reset = int(weekly_reset or 0)
    notes: list[str] = []
    if not advertised_reset or advertised_reset <= now:
        return Surplus(provider=provider, family=family, state="UNKNOWN", weekly_left=float(weekly_pct),
                       ceiling_now=None, ceiling_lead=None, k=k, k_source=k_source, window_h=window_h,
                       hours_to_reset=0.0, deadline_ts=0, weekly_reset_ts=advertised_reset,
                       notes=["no weekly reset time"])
    effective_reset = advertised_reset
    ov = knobs.providers.get(f"{provider}/{family}") or knobs.providers.get(provider)
    if ov:
        if ov.early_reset_buffer_h > 0:
            buffered = int(advertised_reset - ov.early_reset_buffer_h * 3600)
            if buffered < effective_reset:
                effective_reset = buffered
                notes.append(f"early-reset buffer -{ov.early_reset_buffer_h:g}h")
        if ov.reset_before > now and ov.reset_before < effective_reset:
            effective_reset = ov.reset_before
            notes.append(f"reset override {_fmt_ts(ov.reset_before)}")
    hours = max(0.0, (effective_reset - now) / 3600.0)
    base = dict(provider=provider, family=family, weekly_left=float(weekly_pct), k=k,
                k_source=k_source, window_h=window_h, hours_to_reset=hours,
                weekly_reset_ts=int(effective_reset))
    if short_pct is None or k is None:
        # No short window cap: only time limits burn; never call it lost.
        return Surplus(state="OK", ceiling_now=None, ceiling_lead=None, deadline_ts=int(max(now, effective_reset)),
                       notes=notes + ["no short-window cap"], **base)
    c_now = ceiling(now, k, window_h, short_pct, short_reset, effective_reset)
    lead_at = now + knobs.lead_h * 3600
    c_lead = ceiling(lead_at, k, window_h, short_pct, short_reset, effective_reset)
    # Deadline: latest start time whose util-scaled ceiling still covers weekly_left.
    deadline = _deadline(now, weekly_pct, k, window_h, short_pct, short_reset, effective_reset, knobs.util)
    if weekly_pct > c_now:
        state = "LOST"
        notes.append(f"~{weekly_pct - c_now:.0f} pts cannot be spent before reset")
    elif weekly_pct > knobs.util * c_lead:
        state = "RISK"
    else:
        state = "OK"
    if ov and ov.banked_resets and weekly_pct > 0:
        active = [exp for exp in ov.banked_resets if exp == 0 or exp > now]
        if active:
            if state == "OK":
                state = "RISK"
            timed = [e for e in active if e > 0]
            exp_txt = f"expires {_fmt_ts(min(timed))}; " if timed else ""
            notes.append(f"banked reset x{len(active)} ({exp_txt}burn ASAP to redeem)")
    return Surplus(state=state, ceiling_now=c_now, ceiling_lead=c_lead, deadline_ts=deadline,
                   notes=notes, **base)


def _deadline(now, weekly_pct, k, window_h, short_pct, short_reset, weekly_reset, util) -> int:
    lo, hi = now, max(now, float(weekly_reset))
    if util * ceiling(lo, k, window_h, short_pct, short_reset, weekly_reset) < weekly_pct:
        return int(now)
    for _ in range(40):
        mid = (lo + hi) / 2
        if util * ceiling(mid, k, window_h, short_pct, short_reset, weekly_reset) >= weekly_pct:
            lo = mid
        else:
            hi = mid
    return int(lo)


def read_rows(db_path: Path, provider: str) -> list[tuple[int, str, float, int]]:
    if not Path(db_path).exists():
        return []
    with sqlite3.connect(str(db_path)) as conn:
        return conn.execute(
            "SELECT sampled_at, quota_label, pct_remaining, reset_ts FROM quota_samples "
            "WHERE provider = ? AND sampled_at >= ? ORDER BY sampled_at",
            (provider, int(time.time() - LEARN_DAYS * 86400)),
        ).fetchall()


def surplus_for(provider: str, limits: list[dict], rows: list[tuple[int, str, float, int]],
                knobs: Knobs, now: float | None = None) -> list[Surplus]:
    by_label = {l.get("label"): l for l in limits}
    out: list[Surplus] = []
    pairs = PAIRS.get(provider, [("weekly", None)])
    if provider == "agy":
        pairs = [(l, l.removesuffix("_weekly") + "_five_hour") for l in by_label if str(l).endswith("_weekly")]
    for weekly, short in pairs:
        wl = by_label.get(weekly)
        if not wl:
            continue
        family = weekly.removesuffix("_weekly") if weekly != "weekly" else provider
        sl = by_label.get(short) if short else None
        assumed_fresh = False
        if short and sl is None:
            if provider == "agy" and family == "argon":
                short = None  # argon has no short window
            elif provider == "claude":
                # Seen live: claude omits `session` right after a window resets, before the next starts.
                sl = {"label": short, "pct": 100, "reset_ts": 0}
                assumed_fresh = True
            else:
                out.append(Surplus(provider=provider, family=family, state="UNKNOWN", weekly_left=float(wl.get("pct", 0)),
                                   ceiling_now=None, ceiling_lead=None, k=None, k_source="none", window_h=DEFAULT_WINDOW_H,
                                   hours_to_reset=0.0, deadline_ts=0, weekly_reset_ts=int(wl.get("reset_ts") or 0),
                                   notes=[f"no {short} limit in telemetry"]))
                continue
        k = None
        k_source = "none"
        if short:
            k, groups = learn_k(rows, weekly, short, now=now)
            k_source = f"learned({groups} windows)" if k is not None else "default"
            if k is None:
                k = knobs.default_k
        sl_pct = float(sl.get("pct", 100)) if (short and sl) else None
        sl_reset = int(sl.get("reset_ts") or 0) if (short and sl) else 0
        res = evaluate(provider, family, float(wl.get("pct", 0)), int(wl.get("reset_ts") or 0),
                       sl_pct, sl_reset, k, k_source, DEFAULT_WINDOW_H, knobs, now=now)
        res.short_pct, res.short_reset_ts = sl_pct, sl_reset
        if assumed_fresh:
            res.notes.append(f"no {short} limit reported; assumed unstarted window")
        out.append(res)
    return out


def replay(rows: list[tuple[int, str, float, int]], provider: str, knobs: Knobs) -> list[tuple[int, Surplus]]:
    """Evaluate at each sample time using only data up to that time (no leakage)."""
    by_ts: dict[int, list[dict]] = {}
    for ts, label, pct, reset_ts in rows:
        by_ts.setdefault(ts, []).append({"label": label, "pct": pct, "reset_ts": reset_ts})
    out = []
    for ts in sorted(by_ts):
        past = [r for r in rows if r[0] <= ts]
        for s in surplus_for(provider, by_ts[ts], past, knobs, now=ts):
            out.append((ts, s))
    return out


def _fmt_ts(ts: int) -> str:
    return time.strftime("%a %H:%M", time.localtime(ts)) if ts else "-"


def format_inline(items: list[Surplus]) -> list[str]:
    """One-line burnable-quota summaries for embedding in `aiswarm quota` / `aiswarm-quota`."""
    lines: list[str] = []
    for s in items:
        if s.ceiling_now is None:
            continue
        tag = f" [{s.family}]" if s.family != s.provider else ""
        if s.state == "LOST":
            lost = max(0.0, s.weekly_left - s.ceiling_now)
            lines.append(f"surplus{tag}: LOST (~{lost:.0f}% unspendable; burnable {s.ceiling_now:.0f}% vs {s.weekly_left:.0f}% left)")
        elif s.state == "RISK":
            lines.append(f"surplus{tag}: RISK (burnable {s.ceiling_now:.0f}% vs {s.weekly_left:.0f}% left, start by {_fmt_ts(s.deadline_ts)})")
        else:
            lines.append(f"surplus{tag}: OK (burnable {s.ceiling_now:.0f}%, start by {_fmt_ts(s.deadline_ts)})")
    return lines


def compute_all(providers: list[str], knobs: Knobs, db_path: Path, ttl: int = 600,
                force: bool = False) -> list[Surplus]:
    out: list[Surplus] = []
    for p in providers:
        res = get_cached_provider_usage(p, ttl=ttl, force=force)
        out.extend(surplus_for(p, res.get("limits", []), read_rows(db_path, p), knobs))
    return out


def main(argv: list[str]) -> int:
    import argparse
    import json
    ap = argparse.ArgumentParser(
        prog="aiswarm quota surplus",
        description="Will weekly quota expire unspent? Exit 3 if any RISK/LOST. "
                    "Loads per-provider overrides (early_reset_buffer_h, banked_resets, reset_before) from "
                    "~/.config/aiswarm/config.yaml and .aiswarm/config.yaml under `surplus.providers`.",
    )
    ap.add_argument("provider", nargs="*", help="claude codex agy grok (default: all)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--lead", type=float, default=None, help="Hours of idling to look ahead (default: config or 5)")
    ap.add_argument("--util", type=float, default=None, help="Fraction of the ceiling a swarm really burns (default: config or 0.75)")
    ap.add_argument("--default-k", type=float, default=None, help="Weekly pts per short window when history is thin")
    ap.add_argument("--db", type=Path, default=None)
    ap.add_argument("--ttl", type=int, default=600)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    providers = [QUOTA_AGENT_MAP.get(p, p) for p in a.provider] or list(PAIRS)
    db = a.db or QUOTA_DB
    knobs = knobs_from_config(lead_h=a.lead, util=a.util, default_k=a.default_k)
    res = compute_all(providers, knobs, db, a.ttl, a.force)
    if a.json:
        print(json.dumps([s.to_dict() for s in res], indent=2))
    else:
        print(f"{'PROVIDER':14} {'STATE':7} {'LEFT':>5} {'CEIL':>6} {'CEIL+LEAD':>9} {'K':>6}  {'DEADLINE':10} {'RESET':10} K_SOURCE")
        for s in res:
            c = lambda v: f"{v:.0f}" if v is not None else "-"
            k = f"{s.k:.1f}" if s.k is not None else "-"
            print(f"{s.display_name:14} {s.state:7} {s.weekly_left:5.0f} {c(s.ceiling_now):>6} {c(s.ceiling_lead):>9} {k:>6}  "
                  f"{_fmt_ts(s.deadline_ts):10} {_fmt_ts(s.weekly_reset_ts):10} {s.k_source} {' '.join(s.notes)}")
    return 3 if any(s.state in ("RISK", "LOST") for s in res) else 0
