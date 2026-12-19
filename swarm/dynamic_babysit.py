"""Quota-aware dynamic babysit target selection (TASK-98).

Runs from session_worker alongside surplus_wake. Instead of hard-pinning a
periodic scout/slow-kick job to one provider, picks whichever idle eligible
pane currently has the highest quota surplus (honoring `reset_before` and
optional `gate_cmd`), with an optional `fallback_pane` if all are gated.

Repo `.aiswarm/config.yaml` (top-level, single dict or list of dicts):
  dynamic_babysit:
    enabled: true
    interval_secs: 7200
    categories: [light]
    fallback_pane: "0.8"
    clear_before: true
    gate_cmd: "quota-gate"
    prompt: "..."          # or prompt_file: ".aiswarm/prompts/scout.md"
"""
from __future__ import annotations

import shlex
import subprocess
import time
from pathlib import Path

try:
    from . import quota_surplus as qs
    from . import surplus_wake as sw
    from .common import QUOTA_AGENT_MAP, log_send, query_monitor_state
except ImportError:
    import quota_surplus as qs
    import surplus_wake as sw
    from common import QUOTA_AGENT_MAP, log_send, query_monitor_state

STATE_RANK = {"LOST": 2, "RISK": 1, "OK": 0, "UNKNOWN": -1}


def load_jobs(cfg) -> list[dict]:
    """Load top-level `dynamic_babysit` job(s) from the repo's `.aiswarm/config.yaml`."""
    path = getattr(cfg, "path", None)
    if not path or not Path(path).exists():
        return []
    try:
        import yaml
        raw = yaml.safe_load(Path(path).read_text()) or {}
    except Exception:
        return []
    sec = raw.get("dynamic_babysit")
    if isinstance(sec, dict):
        jobs = [sec]
    elif isinstance(sec, list):
        jobs = [j for j in sec if isinstance(j, dict)]
    else:
        return []
    out = []
    for idx, j in enumerate(jobs):
        if not j.get("enabled", True):
            continue
        job = dict(j)
        job.setdefault("name", f"job-{idx}")
        job.setdefault("interval_secs", 7200)
        job.setdefault("clear_before", True)
        out.append(job)
    return out


def _resolve_prompt(cfg, job: dict) -> str:
    if job.get("prompt"):
        return str(job["prompt"]).strip()
    pf = job.get("prompt_file")
    if pf:
        p = Path(pf)
        if not p.is_absolute() and getattr(cfg, "path", None):
            p = Path(cfg.path).parent / p
            if not p.exists():
                p = Path(cfg.path).parent.parent / pf
        if p.exists():
            return p.read_text().strip()
    return ""


def _pane_surplus(results: list[qs.Surplus], agent: str, command: str) -> qs.Surplus | None:
    fam = sw.pane_family(agent, command)
    for s in results:
        if s.provider != agent:
            continue
        if fam is None or s.family == fam:
            return s
    return None


def _rank_key(s: qs.Surplus | None) -> tuple:
    if s is None:
        return (0, -1, 0.0, 0.0)
    has_override = 1 if any("reset override" in n or "banked reset" in n for n in s.notes) else 0
    st_rank = STATE_RANK.get(s.state, -1)
    ratio = (s.weekly_left / s.ceiling_now) if (s.ceiling_now and s.ceiling_now > 0) else (s.weekly_left / 100.0)
    return (has_override, st_rank, ratio, s.weekly_left)


def _passes_gate(gate_cmd: str, agent: str) -> bool:
    if not gate_cmd:
        return True
    try:
        argv = shlex.split(gate_cmd) + [agent]
        proc = subprocess.run(argv, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        return proc.returncode == 0
    except Exception:
        return False


def pick_pane(cfg, job: dict, results: list[qs.Surplus], now: float, *,
              busy: set[str], monitor, pending, gate_fn=None) -> tuple[str | None, str]:
    """Select the best idle eligible pane for `job`. Returns (pane_id, reason)."""
    cats = set(job.get("categories") or [])
    gate_cmd = job.get("gate_cmd") or ""
    check_gate = gate_fn or (lambda agent: _passes_gate(gate_cmd, agent))
    candidates: list[tuple[tuple, str, str]] = []
    for p in cfg.panes:
        if not (p.monitor and p.comms and getattr(p, "tasks_enabled", True)):
            continue
        if cats and not (set(getattr(p, "categories", ()) or ()) & cats):
            continue
        if p.pane in busy or pending(p.pane) or monitor(p.pane) != "idle":
            continue
        agent = QUOTA_AGENT_MAP.get(p.agent or "", p.agent or "")
        s = _pane_surplus(results, agent, p.command)
        if s is not None and s.short_pct is not None and s.short_pct <= 0 and (not s.short_reset_ts or s.short_reset_ts > now):
            continue
        candidates.append((_rank_key(s), p.pane, agent))
    candidates.sort(key=lambda x: x[0], reverse=True)
    for _, pane, agent in candidates:
        if not gate_cmd or check_gate(agent):
            return pane, "surplus"
    fb = job.get("fallback_pane")
    if fb:
        fb = str(fb)
        if fb not in busy and not pending(fb) and monitor(fb) == "idle":
            return fb, "fallback"
    return None, "none"


def tick(cfg, state: dict, now: float | None = None, *, compute=None, busy_panes=None,
         monitor=None, pending=None, send=None, gate_fn=None) -> list[dict]:
    """One pass over configured dynamic_babysit jobs."""
    now = now if now is not None else time.time()
    jobs = load_jobs(cfg)
    if not jobs:
        return []
    last_run: dict[str, float] = state.setdefault("last_run", {})
    due = [j for j in jobs if j["name"] not in last_run or now - last_run[j["name"]] >= float(j["interval_secs"])]
    if not due:
        return []
    st = sw.settings(cfg)
    knobs = qs.knobs_from_config(st)
    provs = sorted({QUOTA_AGENT_MAP.get(p.agent or "", p.agent or "") for p in cfg.panes
                    if p.monitor and p.comms and QUOTA_AGENT_MAP.get(p.agent or "", p.agent or "") in qs.PAIRS})
    if compute is None:
        compute = lambda ps: qs.compute_all(ps, knobs, qs.QUOTA_DB, ttl=int(st["ttl"]))
    results = compute(provs) if provs else []
    monitor = monitor or (lambda pane: query_monitor_state(cfg.session_name, pane))
    pending = pending or (lambda pane: sw.has_pending(cfg.session_name, pane))
    send = send or (lambda pane, msg: log_send(cfg.session_name, pane, msg, sender="dynamic-babysit",
                                               meta={"dynamic_babysit": True}))
    busy = busy_panes if callable(busy_panes) else (lambda: busy_panes or set())
    actions: list[dict] = []
    used_panes: set[str] = set()
    for job in due:
        prompt = _resolve_prompt(cfg, job)
        if not prompt:
            continue
        pane, reason = pick_pane(cfg, job, results, now, busy=busy() | used_panes,
                                 monitor=monitor, pending=pending, gate_fn=gate_fn)
        if not pane:
            continue
        if job.get("clear_before", True):
            send(pane, "/clear")
        send(pane, prompt)
        last_run[job["name"]] = now
        used_panes.add(pane)
        actions.append({"job": job["name"], "pane": pane, "reason": reason})
        print(f"dynamic-babysit {cfg.session_name}:{pane} job={job['name']} ({reason})", flush=True)
    return actions
