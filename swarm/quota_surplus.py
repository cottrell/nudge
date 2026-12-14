"""Quota rot detection: will weekly quota expire unspent?

The short window (5h session) caps how much weekly quota can burn per window.
k = weekly pts burned per full short window, learned from history.
ceiling(t) = weekly pts still burnable if work starts at time t.
States: LOST if weekly_left > ceiling(now); RISK if weekly_left > util * ceiling(now + lead); else OK.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, asdict, field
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
class Knobs:
    lead_h: float = 5.0
    util: float = 0.75
    default_k: float = DEFAULT_K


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
    hours = max(0.0, (weekly_reset - now) / 3600.0) if weekly_reset else 0.0
    notes: list[str] = []
    base = dict(provider=provider, family=family, weekly_left=float(weekly_pct), k=k,
                k_source=k_source, window_h=window_h, hours_to_reset=hours,
                weekly_reset_ts=int(weekly_reset or 0))
    if not weekly_reset or weekly_reset <= now:
        return Surplus(state="UNKNOWN", ceiling_now=None, ceiling_lead=None, deadline_ts=0,
                       notes=["no weekly reset time"], **base)
    if short_pct is None or k is None:
        # No short window cap: only time limits burn; never call it lost.
        return Surplus(state="OK", ceiling_now=None, ceiling_lead=None, deadline_ts=int(weekly_reset),
                       notes=["no short-window cap"], **base)
    c_now = ceiling(now, k, window_h, short_pct, short_reset, weekly_reset)
    lead_at = now + knobs.lead_h * 3600
    c_lead = ceiling(lead_at, k, window_h, short_pct, short_reset, weekly_reset)
    # Deadline: latest start time whose util-scaled ceiling still covers weekly_left.
    deadline = _deadline(now, weekly_pct, k, window_h, short_pct, short_reset, weekly_reset, knobs.util)
    if weekly_pct > c_now:
        state = "LOST"
        notes.append(f"~{weekly_pct - c_now:.0f} pts cannot be spent before reset")
    elif weekly_pct > knobs.util * c_lead:
        state = "RISK"
    else:
        state = "OK"
    return Surplus(state=state, ceiling_now=c_now, ceiling_lead=c_lead, deadline_ts=deadline,
                   notes=notes, **base)


def _deadline(now, weekly_pct, k, window_h, short_pct, short_reset, weekly_reset, util) -> int:
    lo, hi = now, float(weekly_reset)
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
    ap = argparse.ArgumentParser(prog="aiswarm quota surplus",
                                 description="Will weekly quota expire unspent? Exit 3 if any RISK/LOST.")
    ap.add_argument("provider", nargs="*", help="claude codex agy grok (default: all)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--lead", type=float, default=Knobs.lead_h, help="Hours of idling to look ahead (default 5)")
    ap.add_argument("--util", type=float, default=Knobs.util, help="Fraction of the ceiling a swarm really burns (default 0.75)")
    ap.add_argument("--default-k", type=float, default=DEFAULT_K, help="Weekly pts per short window when history is thin")
    ap.add_argument("--db", type=Path, default=None)
    ap.add_argument("--ttl", type=int, default=600)
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    providers = [QUOTA_AGENT_MAP.get(p, p) for p in a.provider] or list(PAIRS)
    db = a.db or QUOTA_DB
    res = compute_all(providers, Knobs(a.lead, a.util, a.default_k), db, a.ttl, a.force)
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
