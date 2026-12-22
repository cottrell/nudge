"""Wake idle panes with filler work when their provider's weekly quota will rot (TASK-95).

Runs from session_worker. Idle agents cannot wake themselves, so this lives in nudge.
Config (optional, top-level YAML):
  surplus: {enabled: true, poll_secs: 600, cooldown_secs: 1800, lead_h: 5, util: 0.75, ping: true, filler: [..]}
"""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from pathlib import Path

try:
    from . import quota_surplus as qs
    from .common import (QUOTA_AGENT_MAP, agy_family, get_pending_any, get_pending_broadcasts, get_pending_events,
                         log_send, query_monitor_state)
except ImportError:
    import quota_surplus as qs
    from common import (QUOTA_AGENT_MAP, agy_family, get_pending_any, get_pending_broadcasts, get_pending_events,
                        log_send, query_monitor_state)

DEFAULTS = {"enabled": False, "poll_secs": 600, "cooldown_secs": 1800, "lead_h": 5.0,
            "util": 0.75, "ping": True, "alert_command": None, "ttl": 1800, "min_burnable": 2.0,
            "empty_queue_alert_cooldown_secs": 43200}
FILLER = [
    "add or tighten tests for recently changed code",
    "review the last ~10 commits for bugs; fix real ones",
    "find doc drift (README/docs vs code) and fix it",
    "find dead code or stale config and remove it",
    "refresh graphify-out if the repo uses it, then look for one structural cleanup",
]
PING_DIR = Path(os.environ.get("AISWARM_SURPLUS_DIR") or Path.home() / ".local/share/aiswarm/surplus")


def has_pending(session: str, pane: str) -> bool:
    """Direct, broadcast, or unclaimed `any` work waiting: an idle pane will get it soon, so do not pile on."""
    return bool(get_pending_events(session, pane) or get_pending_broadcasts(session, pane)
                or get_pending_any(session, due_only=True))


def settings(cfg) -> dict:
    out = dict(DEFAULTS)
    loaded = qs.load_surplus_config(getattr(cfg, "path", None))
    out.update(loaded)
    if not out.get("alert_command") and os.environ.get("AISWARM_ALERT_CMD"):
        out["alert_command"] = os.environ["AISWARM_ALERT_CMD"]
    return out


def pane_family(agent: str, command: str) -> str | None:
    """agy panes burn only their model family's quota; None = provider-level."""
    return agy_family(command) if agent == "agy" else None


def at_risk(results: list[qs.Surplus], agent: str, command: str, now: float,
            min_burnable: float = 0.0) -> qs.Surplus | None:
    fam = pane_family(agent, command)
    for s in results:
        if s.provider != agent or s.state not in ("RISK", "LOST"):
            continue
        if s.short_window_exhausted(now):
            continue  # short window exhausted: the pane cannot work until it resets
        if s.ceiling_now is not None and s.ceiling_now < min_burnable:
            continue  # nothing worth waking for
        if fam is None or s.family == fam:
            return s
    return None


def filler_tasks(cfg) -> list[str]:
    """Unassigned To Do `filler` tasks that pass the dispatcher's not-before and dependency gates."""
    try:
        from . import tasksctl as tc
    except ImportError:
        import tasksctl as tc
    try:
        proc = tc._run_backlog(cfg, ["task", "list", "-s", "To Do", "-l", "filler", "--unassigned", "--json", "--limit", "50"])
        tasks = tc.parse_task_list_json(tc._json_or_raise(proc, "filler list"))
        cache: dict = {}
        return [f"{t.id} - {t.title}" for t in tasks
                if not tc.task_deferred(t.labels) and not tc.dependency_gate(cfg, t.id, cache=cache).blocked][:10]
    except Exception as exc:
        print(f"surplus-wake filler lookup failed: {exc}", flush=True)
        return []


def filler_items(st: dict) -> list[str]:
    """`surplus.filler` replaces the built-in list; anything but a list with text in it falls back."""
    raw = st.get("filler")
    items = [x.strip() for x in raw if isinstance(x, str) and x.strip()] if isinstance(raw, list) else []
    return items or FILLER


def next_filler(state: dict, pane: str, items: list[str]) -> str:
    """Round-robin that never repeats a pane's last item: with as many panes as items, plain
    rotation hands every pane the same job forever."""
    last = state.setdefault("last_filler", {})
    seq = state.get("seq", 0)
    if len(items) > 1 and items[seq % len(items)] == last.get(pane):
        seq += 1
    state["seq"] = seq + 1
    last[pane] = items[seq % len(items)]
    return last[pane]


def build_prompt(s: qs.Surplus, task: str | None, filler: str) -> str:
    when = time.strftime("%a %H:%M", time.localtime(s.weekly_reset_ts))
    head = (f"[quota surplus] {s.display_name} weekly quota is {s.state}: {s.weekly_left:.0f}% left, resets {when}, "
            f"only ~{(s.ceiling_now or 0):.0f}% still burnable. Unused quota is wasted; spend it on useful work now.")
    if task:
        body = (f"Take filler backlog task {task}. First set yourself as assignee + In Progress via the backlog CLI; "
                "if someone already holds it, do this instead: " + filler.rstrip(".") + ".")
    else:
        body = f"No filler tasks queued. Do this: {filler.rstrip('.')}."
    tail = ("Keep changes small and safe, run tests, commit your own files. "
            "Before going idle run `aiswarm quota surplus` again.")
    return f"{head}\n{body}\n{tail}"


def _run_alert(cmd_spec, title: str, msg: str) -> bool:
    if not cmd_spec:
        return False
    parts = list(cmd_spec) if isinstance(cmd_spec, (list, tuple)) else shlex.split(str(cmd_spec))
    argv = [p.replace("{title}", title).replace("{message}", msg) for p in parts]
    env = {**os.environ, "AISWARM_ALERT_TITLE": title, "AISWARM_ALERT_MESSAGE": msg}
    subprocess.run(argv, check=False, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    return True


def _ping_once(cfg, s: qs.Surplus, alert_command=None) -> bool:
    """One alert per provider/family per weekly cycle (RISK or LOST), across all swarms.
    No-op unless `alert_command` (or $AISWARM_ALERT_CMD) is configured.
    Reset hour, not epoch: relative resets drift by seconds between probes."""
    cmd_spec = alert_command if alert_command is not None else os.environ.get("AISWARM_ALERT_CMD")
    if not cmd_spec:
        return False
    PING_DIR.mkdir(parents=True, exist_ok=True)
    hour = round(s.weekly_reset_ts / 3600)
    if any((PING_DIR / f"{s.provider}-{s.family}-{h}").exists() for h in (hour - 1, hour + 1)):
        return False
    key = PING_DIR / f"{s.provider}-{s.family}-{hour}"
    try:
        fd = os.open(key, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    os.write(fd, json.dumps({"swarm": cfg.session_name, "ts": time.time()}).encode())
    os.close(fd)
    title = f"{cfg.session_name} surplus-wake"
    msg = (f"{s.display_name} weekly quota {s.state}: {s.weekly_left:.0f}% left, resets "
           f"{time.strftime('%a %H:%M', time.localtime(s.weekly_reset_ts))}. Waking idle panes.")
    return _run_alert(cmd_spec, title, msg)


def _queue_counts(cfg) -> tuple[int, int] | None:
    """Return (ready_candidates, auto_proposed_count) when tasks are enabled, else None."""
    try:
        from . import tasksctl as tc
    except ImportError:
        import tasksctl as tc
    try:
        if not tc.is_group_enabled(cfg):
            return None
        ready = len(tc.list_candidate_tasks(cfg))
        proposed = 0
        try:
            proc = tc._run_backlog(cfg, ["task", "list", "-s", "To Do", "-l", "auto-proposed", "--json", "--limit", "50"])
            if proc.returncode == 0:
                proposed = len(tc.parse_task_list_json(tc._json_or_raise(proc, "auto-proposed list")))
        except Exception:
            pass
        return ready, proposed
    except Exception:
        return None


def check_empty_queue_alerts(cfg, results: list[qs.Surplus], state: dict, now: float, *,
                             st: dict, busy: set[str], monitor, pending,
                             queue_counts=None, alert_fn=None) -> list[dict]:
    """Rate-limited alert when tasks queue is empty while a provider is in RISK/LOST with an idle pane."""
    cmd_spec = st.get("alert_command") or os.environ.get("AISWARM_ALERT_CMD")
    if not st.get("ping") or (not cmd_spec and alert_fn is None):
        return []
    cooldown = float(st.get("empty_queue_alert_cooldown_secs", 43200))
    last_alert: dict[tuple[str, str], float] = state.setdefault("last_empty_alert", {})
    # Reset cooldown for any provider/family that currently holds an active task assignment.
    for p in cfg.panes:
        if p.pane in busy:
            a = QUOTA_AGENT_MAP.get(p.agent or "", p.agent or "")
            fam = pane_family(a, p.command) or a
            last_alert.pop((a, fam), None)
    qc = queue_counts(cfg) if queue_counts is not None else _queue_counts(cfg)
    if qc is None or qc[0] > 0:
        return []
    _, proposed = qc
    min_burn = float(st.get("min_burnable", 2.0))
    fired: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for p in cfg.panes:
        if not (p.monitor and p.comms and getattr(p, "tasks_enabled", True)):
            continue
        a = QUOTA_AGENT_MAP.get(p.agent or "", p.agent or "")
        if a not in qs.PAIRS:
            continue
        s = at_risk(results, a, p.command, now, min_burn)
        if s is None:
            continue
        key = (s.provider, s.family)
        if key in seen:
            continue
        if p.pane in busy or pending(p.pane) or monitor(p.pane) != "idle":
            continue
        if key in last_alert and now - last_alert[key] < cooldown:
            continue
        seen.add(key)
        hrs = max(0.0, s.hours_to_reset)
        prop_part = f", {proposed} auto-proposed waiting" if proposed else ""
        title = f"{cfg.session_name} empty queue"
        msg = (f"{cfg.session_name}: {s.display_name} {s.weekly_left:.0f}% left "
               f"(resets in {hrs:.0f}h), auto queue empty{prop_part}")
        if alert_fn is not None:
            alert_fn(title, msg)
        else:
            _run_alert(cmd_spec, title, msg)
        last_alert[key] = now
        fired.append({"provider": s.provider, "family": s.family, "state": s.state, "msg": msg})
    return fired


def tick(cfg, state: dict, now: float | None = None, *, compute=None, busy_panes=None,
         monitor=None, pending=None, send=None, ping=None) -> list[dict]:
    """One pass. `state` persists in memory across calls: {'last_wake': {pane: ts}, 'seq': n}."""
    now = now if now is not None else time.time()
    st = settings(cfg)
    if not st.get("enabled"):
        return []
    agents = {}
    for p in cfg.panes:
        a = QUOTA_AGENT_MAP.get(p.agent or "", p.agent or "")
        if p.monitor and p.comms and a in qs.PAIRS:
            agents[p.pane] = (a, p.command)
    if not agents:
        return []
    knobs = qs.knobs_from_config(st)
    if compute is None:
        compute = lambda provs: qs.compute_all(provs, knobs, qs.QUOTA_DB, ttl=int(st["ttl"]))
    results = compute(sorted({a for a, _ in agents.values()}))
    monitor = monitor or (lambda pane: query_monitor_state(cfg.session_name, pane))
    pending = pending or (lambda pane: has_pending(cfg.session_name, pane))
    send = send or (lambda pane, msg: log_send(cfg.session_name, pane, msg, sender="surplus-wake",
                                               meta={"surplus": True}))
    ping = ping or (lambda s: _ping_once(cfg, s, st.get("alert_command")))
    last = state.setdefault("last_wake", {})
    # busy_panes: set, or callable re-read right before each send (dispatcher runs concurrently).
    busy = busy_panes if callable(busy_panes) else (lambda: busy_panes or set())
    min_burn = float(st["min_burnable"])
    items = filler_items(st)
    # Slow lookup first, so the idle/pending/assignment checks sit right before the send.
    tasks = filler_tasks(cfg) if any(at_risk(results, a, c, now, min_burn) for a, c in agents.values()) else []
    actions = []
    pinged = set()
    for pane, (agent, command) in agents.items():
        s = at_risk(results, agent, command, now, min_burn)
        if s is None:
            continue
        key = (s.provider, s.family)
        if st.get("ping") and key not in pinged:
            pinged.add(key)
            try:
                ping(s)
            except Exception as exc:
                print(f"surplus-wake ping failed: {exc}", flush=True)
        if pane in last and now - last[pane] < float(st["cooldown_secs"]):
            continue
        if pending(pane) or monitor(pane) != "idle" or pane in busy():
            continue
        msg = build_prompt(s, tasks.pop(0) if tasks else None, next_filler(state, pane, items))
        send(pane, msg)
        last[pane] = now
        actions.append({"pane": pane, "provider": s.provider, "family": s.family, "state": s.state})
        print(f"surplus-wake {cfg.session_name}:{pane} {s.provider}/{s.family} {s.state}", flush=True)
    check_empty_queue_alerts(cfg, results, state, now, st=st, busy=busy(), monitor=monitor, pending=pending)
    return actions
