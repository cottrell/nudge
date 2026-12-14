"""Wake idle panes with filler work when their provider's weekly quota will rot (TASK-95).

Runs from session_worker. Idle agents cannot wake themselves, so this lives in nudge.
Config (optional, top-level YAML):
  surplus: {enabled: true, poll_secs: 600, cooldown_secs: 1800, lead_h: 5, util: 0.75, ping: true}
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

DEFAULTS = {"enabled": True, "poll_secs": 600, "cooldown_secs": 1800, "lead_h": 5.0,
            "util": 0.75, "ping": True, "alert_command": None, "ttl": 1800, "min_burnable": 2.0}
FILLER = [
    "add or tighten tests for recently changed code",
    "review the last ~10 commits for bugs; fix real ones",
    "find doc drift (README/docs vs code) and fix it",
    "find dead code or stale config and remove it",
    "refresh graphify-out if the repo uses it, then look for one structural cleanup",
]
PING_DIR = Path(os.environ.get("AISWARM_SURPLUS_DIR") or Path.home() / ".local/share/aiswarm/surplus")


def _user_config_path() -> Path:
    if os.environ.get("AISWARM_USER_CONFIG"):
        return Path(os.environ["AISWARM_USER_CONFIG"]).expanduser()
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return xdg / "aiswarm" / "config.yaml"


def has_pending(session: str, pane: str) -> bool:
    """Direct, broadcast, or unclaimed `any` work waiting: an idle pane will get it soon, so do not pile on."""
    return bool(get_pending_events(session, pane) or get_pending_broadcasts(session, pane)
                or get_pending_any(session, due_only=True))


def settings(cfg) -> dict:
    out = dict(DEFAULTS)
    try:
        import yaml
    except Exception:
        yaml = None
    if yaml is not None:
        for path in (_user_config_path(), getattr(cfg, "path", None)):
            if not path:
                continue
            try:
                p = Path(path)
                if p.exists():
                    raw = yaml.safe_load(p.read_text()) or {}
                    if isinstance(raw.get("surplus"), dict):
                        out.update(raw["surplus"])
            except Exception:
                pass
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
        if s.short_pct is not None and s.short_pct <= 0 and (not s.short_reset_ts or s.short_reset_ts > now):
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


def build_prompt(s: qs.Surplus, task: str | None, seq: int) -> str:
    when = time.strftime("%a %H:%M", time.localtime(s.weekly_reset_ts))
    head = (f"[quota surplus] {s.display_name} weekly quota is {s.state}: {s.weekly_left:.0f}% left, resets {when}, "
            f"only ~{(s.ceiling_now or 0):.0f}% still burnable. Unused quota is wasted; spend it on useful work now.")
    if task:
        body = (f"Take filler backlog task {task}. First set yourself as assignee + In Progress via the backlog CLI; "
                "if someone already holds it, do a fixed filler item instead.")
    else:
        body = f"No filler tasks queued. Do this: {FILLER[seq % len(FILLER)]}."
    tail = ("Keep changes small and safe, run tests, commit your own files. "
            "Before going idle run `aiswarm quota surplus` again.")
    return f"{head}\n{body}\n{tail}"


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
    parts = list(cmd_spec) if isinstance(cmd_spec, (list, tuple)) else shlex.split(str(cmd_spec))
    argv = [p.replace("{title}", title).replace("{message}", msg) for p in parts]
    env = {**os.environ, "AISWARM_ALERT_TITLE": title, "AISWARM_ALERT_MESSAGE": msg}
    subprocess.run(argv, check=False, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    return True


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
    knobs = qs.Knobs(float(st["lead_h"]), float(st["util"]))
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
        seq = state.get("seq", 0)
        state["seq"] = seq + 1
        msg = build_prompt(s, tasks.pop(0) if tasks else None, seq)
        send(pane, msg)
        last[pane] = now
        actions.append({"pane": pane, "provider": s.provider, "family": s.family, "state": s.state})
        print(f"surplus-wake {cfg.session_name}:{pane} {s.provider}/{s.family} {s.state}", flush=True)
    return actions
