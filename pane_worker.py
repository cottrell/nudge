#!/usr/bin/env python3
"""Shared per-pane state machine used by the compatibility worker and supervisor."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

_ROOT_DIR = Path(__file__).resolve().parent
_TMUX_SEND = _ROOT_DIR / "tmux-send"
try:
    sys.path.insert(0, str(_ROOT_DIR / "swarm"))
    from common import QUOTA_AGENT_MAP, agy_family, get_cached_provider_usage, query_monitor_socket
except Exception:
    get_cached_provider_usage = None
    from common import QUOTA_AGENT_MAP, agy_family, query_monitor_socket

_quota_refresh: set[str] = set()
_quota_lock = threading.Lock()


def _quota_agent(agent: str) -> str:
    return QUOTA_AGENT_MAP.get(agent, agent)


def _ensure_quota_refresh(agent: str, interval: int) -> None:
    agent = _quota_agent(agent)
    if agent not in ("claude", "codex", "agy") or not get_cached_provider_usage:
        return
    with _quota_lock:
        if agent in _quota_refresh:
            return
        _quota_refresh.add(agent)
    def refresh() -> None:
        while True:
            time.sleep(max(60, interval - 60))
            try: get_cached_provider_usage(agent, ttl=0, force=True)
            except Exception: pass
    threading.Thread(target=refresh, daemon=True, name=f"quota-refresh-{agent}").start()


def _normalise_target(target: str) -> str:
    if ":" not in target:
        return target + ":0.0"
    session, pane = target.split(":", 1)
    return f"{session}:{pane if '.' in pane else pane + '.0'}"


def load_spec(path: Path, cached: tuple[int, dict | None] | None) -> tuple[dict | None, tuple[int, dict | None] | None]:
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return None, None
    if cached and cached[0] == mtime:
        return cached[1], cached
    try:
        spec = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        spec = None
    return spec, (mtime, spec)


def _send_message(target: str, msg: str, simulate: bool = False) -> None:
    if simulate: return
    subprocess.run([str(_TMUX_SEND), "--no-prefix", target, msg], check=False)


def _capture_pane_tail(target: str, lines: int = 30) -> str:
    try:
        res = subprocess.run(
            ["tmux", "capture-pane", "-p", "-t", target, "-S", f"-{lines}"],
            capture_output=True, text=True, timeout=5, check=False,
        )
        return res.stdout if res.returncode == 0 else ""
    except Exception:
        return ""


_PROMPT_CLEAR_RE = re.compile(r"^\s*[›❯>$]\s*/clear\b")
_CTX_USED_RE = re.compile(r"(\d+(?:\.\d+)?)%\s*(?:ctx|context\b)(?!\s*left)", re.IGNORECASE)
_CTX_LEFT_RE = re.compile(r"(\d+(?:\.\d+)?)%\s+context\s+left\b", re.IGNORECASE)


def _verify_clear_output(before: str, after: str, agent: str = "") -> tuple[bool, str]:
    """Check whether /clear actually reset the pane instead of getting dropped or stuck."""
    if not after:
        return True, "no capture"
    for line in after.splitlines():
        if _PROMPT_CLEAR_RE.search(line):
            return False, f"input prompt still contains /clear: {line.strip()!r}"
    b_used = [float(m.group(1)) for m in _CTX_USED_RE.finditer(before or "")]
    a_used = [float(m.group(1)) for m in _CTX_USED_RE.finditer(after)]
    if b_used and a_used:
        b_val, a_val = b_used[-1], a_used[-1]
        if a_val < b_val:
            return True, f"ctx dropped {b_val:g}% -> {a_val:g}%"
        if a_val >= 20.0:
            return False, f"ctx did not drop ({b_val:g}% -> {a_val:g}%)"
    b_left = [float(m.group(1)) for m in _CTX_LEFT_RE.finditer(before or "")]
    a_left = [float(m.group(1)) for m in _CTX_LEFT_RE.finditer(after)]
    if b_left and a_left:
        b_val, a_val = b_left[-1], a_left[-1]
        if a_val > b_val:
            return True, f"context left rose {b_val:g}% -> {a_val:g}%"
        if b_val < 90.0 and a_val <= b_val:
            return False, f"context left did not reset ({b_val:g}% -> {a_val:g}%)"
    return True, "ok"


def _format_delivered_message(payload: str, sender: str | None) -> str:
    if not sender:
        return payload
    s = sender.strip()
    if not s or s in ("babysitter", "tasks", "cli clear"):
        return payload
    if payload.startswith("/clear") or payload.startswith("aiswarm-send"):
        return payload
    return f"aiswarm-send: from {s}: {payload}"


_LOOP_EXEMPT_SENDERS = frozenset({
    "", "babysitter", "dynamic-babysit", "surplus-wake", "tasks", "tasks-dispatch", "cli clear",
})
_recent_deliveries: dict[tuple[str, str, str, str], list[float]] = {}


def _is_duplicate_loop(session: str, pane: str, sender: str | None, payload: str,
                       *, now: float | None = None, window_secs: float = 120.0,
                       max_count: int = 3) -> bool:
    """Return True if the same (sender, payload) was already delivered >= max_count times in window_secs."""
    s = (sender or "").strip()
    if s in _LOOP_EXEMPT_SENDERS or payload.strip() == "/clear":
        return False
    t = time.time() if now is None else now
    key = (session, pane, s, payload.strip())
    cutoff = t - window_secs
    hist = [ts for ts in _recent_deliveries.get(key, ()) if ts >= cutoff]
    if len(hist) >= max_count:
        _recent_deliveries[key] = hist
        return True
    hist.append(t)
    _recent_deliveries[key] = hist
    return False


def _drain_comms(session: str, target: str, pane: str, simulate: bool = False,
                 spec: dict | None = None, claim_any_message: bool = False,
                 idle_secs: float | None = None, clear_idle_secs: float = 5.0) -> None:
    try:
        from common import (advance_broadcast_cursor, advance_cursor, claim_any,
                            claim_delivery,
                            get_pending_broadcasts, get_pending_events, log_ack, log_send)
        if spec is None:
            stem = f"babysit-{pane.replace('.', '-')}"
            spec_path = Path("/tmp/nudge-swarm") / session / f"{stem}.json"
            if spec_path.exists():
                try:
                    spec = json.loads(spec_path.read_text())
                except Exception:
                    pass

        if claim_any_message and not simulate:
            claim_any(session, pane, (spec or {}).get("categories") or [])
        pending = get_pending_events(session, pane)
        for eid, _ts, sender, _etype, payload, _meta in pending:
            out_msg = _format_delivered_message(payload, sender)
            is_clear = out_msg.strip() == "/clear" or _etype == "clear"
            if is_clear and idle_secs is not None and idle_secs < clear_idle_secs:
                return  # wait for sustained idle before firing /clear or anything behind it
            if not claim_delivery(session, pane, eid):
                advance_cursor(session, pane, eid)
                continue  # unsent
            if not is_clear and _is_duplicate_loop(session, pane, sender, payload):
                msg_err = f"WARNING: loop-dropped duplicate msg id={eid} for {session}:{pane} from {sender}: {payload[:80]}"
                print(msg_err, file=sys.stderr, flush=True)
                _log_nudge(session, target, "loop_dropped", f"from={sender} {payload}")
                log_send(
                    session, f"{pane}:ack", "", sender="consumer", etype="loop-dropped",
                    meta={"acked_event_id": eid, "acked_recipient": pane, "pane": pane, "target": target, "delivery": "loop-dropped"},
                )
                advance_cursor(session, pane, eid)
                continue
            before = _capture_pane_tail(target) if (is_clear and not simulate) else ""
            _send_message(target, out_msg, simulate)
            log_ack(session, pane, eid, pane, target)
            advance_cursor(session, pane, eid)
            if is_clear:
                if not simulate:
                    time.sleep(float(os.environ.get("AISWARM_CLEAR_VERIFY_DELAY", "1.5")))
                    after = _capture_pane_tail(target)
                    ok, detail = _verify_clear_output(before, after, agent=(spec or {}).get("agent", ""))
                    if not ok:
                        msg_err = f"WARNING: /clear verification FAILED for {session}:{pane} ({target}): {detail}"
                        print(msg_err, file=sys.stderr, flush=True)
                        _log_nudge(session, target, "clear_failed", detail)
                return  # stop draining so follow-up prompts wait for /clear to settle
        bcasts = get_pending_broadcasts(session, pane)
        for eid, _ts, sender, _etype, payload, meta in bcasts:
            if spec is not None:
                agent = spec.get("agent")
                if not agent:
                    advance_broadcast_cursor(session, pane, eid)
                    continue
                monitor = spec.get("monitor")
                if monitor is None:
                    monitor = True
                include_nonmonitored = False
                if meta:
                    try:
                        meta_dict = json.loads(meta) if isinstance(meta, str) else meta
                        if isinstance(meta_dict, dict):
                            include_nonmonitored = meta_dict.get("include_nonmonitored", False)
                    except Exception:
                        pass
                if not include_nonmonitored and not monitor:
                    advance_broadcast_cursor(session, pane, eid)
                    continue
            out_msg = _format_delivered_message(payload, sender)
            is_clear = out_msg.strip() == "/clear" or _etype == "clear"
            if is_clear and idle_secs is not None and idle_secs < clear_idle_secs:
                return
            if not claim_delivery(session, f"{pane}:bcast", eid, cancel_key="__broadcast__"):
                advance_broadcast_cursor(session, pane, eid)
                continue  # unsent
            before = _capture_pane_tail(target) if (is_clear and not simulate) else ""
            _send_message(target, out_msg, simulate)
            log_ack(session, pane, eid, "__broadcast__", target)
            advance_broadcast_cursor(session, pane, eid)
            if is_clear:
                if not simulate:
                    time.sleep(float(os.environ.get("AISWARM_CLEAR_VERIFY_DELAY", "1.5")))
                    after = _capture_pane_tail(target)
                    ok, detail = _verify_clear_output(before, after, agent=(spec or {}).get("agent", ""))
                    if not ok:
                        msg_err = f"WARNING: /clear verification FAILED for {session}:{pane} ({target}): {detail}"
                        print(msg_err, file=sys.stderr, flush=True)
                        _log_nudge(session, target, "clear_failed", detail)
                return
    except Exception as exc:
        print(f"comms error {session}:{pane}: {exc}", flush=True)


def _deliver(session: str, target: str, pane: str, msg: str, etype: str = "babysit",
             via_log: bool | None = None, simulate: bool = False) -> None:
    if simulate: return
    if via_log is None: via_log = os.environ.get("BABYSIT_VIA_LOG", "1") == "1"
    if via_log:
        try:
            from common import log_send
            log_send(session, pane, msg, sender="babysitter", etype=etype)
            _drain_comms(session, target, pane, simulate)
            return
        except Exception: pass
    _send_message(target, msg, simulate)


def _log_nudge(session: str, target: str, reason: str, msg: str) -> None:
    path = os.environ.get("BABYSIT_LOG_FILE") or "nudge.log"
    try:
        with open(path, "a", encoding="utf-8") as log:
            log.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} | {session:20} | {target:16} | {reason:15} | {msg[:60]}\n")
    except OSError: pass


def _write_state(path: str | None, target: str, interval: int, state: str, action: str,
                 last_nudge: int, nonidle_since: int, next_poll: int, next_force: int,
                 next_nudge: int = 0, ema: dict | None = None) -> None:
    if not path: return
    out = {"target": target, "interval_secs": interval, "last_monitor_state": state,
           "last_action": action, "last_nudge_at": last_nudge,
           "nonidle_since": nonidle_since or None, "next_poll_at": next_poll,
           "next_force_nudge_at": next_force, "next_nudge_at": next_nudge}
    if ema: out["ema"] = ema
    dest = Path(path); dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".tmp"); tmp.write_text(json.dumps(out) + "\n"); tmp.replace(dest)


def _own_family_limits(agent: str, command: str, limits: list) -> list:
    """agy reports three independent families; another family's full or empty
    window must not pace this pane. Unmatched labels fall back to all."""
    if agent != "agy":
        return limits
    prefix = agy_family(command) + "_"
    mine = [x for x in limits if str(x.get("label", "")).startswith(prefix)]
    return mine or limits


class PaneWorker:
    """Stateful original pane loop, advanced one non-blocking poll at a time."""
    def __init__(self, session: str, pane: str, state_file: str | None = None):
        self.session, self.pane, self.target = session, pane, f"{session}:{pane}"
        self.state_file = state_file
        self.last_poll = 0.0; self.nonidle_since = 0; self.next_nudge_at = 0
        self.idle_since = 0.0
        self.nudge_count = 0; self.mu = 5.0; self.sigma = 2.0
        self.pct_at_nudge = None; self.nudge_sent_ts = 0.0
        self.current_pct = None; self.current_reset_ts = None; self.stats_last_probe = 0.0
        self.initial_comms = True

    def _quota(self, spec: dict, now_f: float) -> None:
        agent = _quota_agent(spec.get("agent", ""))
        _ensure_quota_refresh(agent, int(spec.get("quota_probe_secs", 300)))
        if agent not in ("claude", "codex", "agy") or now_f - self.stats_last_probe < int(spec.get("quota_probe_secs", 300)):
            return
        try:
            result = get_cached_provider_usage(agent, ttl=30, force=False) if get_cached_provider_usage else {}
            limits = result.get("limits") or (result.get("parsed") or {}).get("limits") or []
            limits = _own_family_limits(agent, spec.get("command", ""), limits)
            pcts = [x.get("pct") for x in limits if x.get("pct") is not None]
            resets = [x.get("reset_ts", 0) for x in limits if x.get("reset_ts", 0)]
            if pcts: self.current_pct = min(pcts); self.current_reset_ts = min(resets) if resets else None
        except Exception as exc:
            print(f"quota error {self.target}: {exc}", flush=True)
        self.stats_last_probe = now_f

    def _next_wait(self, spec: dict, now_f: float) -> int:
        alpha = float(spec.get("ema_alpha", .30)); k_var = float(spec.get("ema_k_var", 0))
        safety = float(spec.get("ema_safety", .92)); warmup = int(spec.get("ema_warmup", 3))
        if self.pct_at_nudge is not None and self.current_pct is not None and self.nudge_sent_ts:
            consumed = self.pct_at_nudge - self.current_pct
            if consumed > 0:
                self.mu = alpha * consumed + (1 - alpha) * self.mu
                self.sigma = alpha * abs(consumed - self.mu) + (1 - alpha) * self.sigma
        if self.nudge_count >= warmup and self.current_pct is not None and self.current_reset_ts and self.current_reset_ts > now_f:
            tau = max(self.current_reset_ts - now_f, 3600.) * (self.mu + k_var * self.sigma) / max(self.current_pct, 1.) / safety
            return int(max(int(spec.get("ema_min_wait", 30)), min(int(spec.get("ema_max_wait", 1200)), tau - (now_f - self.nudge_sent_ts))))
        return int(spec.get("interval_secs", 60))

    def tick(self, spec: dict, now_f: float | None = None) -> None:
        now_f = time.time() if now_f is None else now_f; now = int(now_f)
        interval = int(spec.get("interval_secs") or 5); poll = min(5, interval)
        if now_f - self.last_poll < poll: return
        self.last_poll = now_f
        self.state_file = spec.get("state_file") or self.state_file
        target = str(spec.get("target") or self.target); self.target = target
        simulate = bool(spec.get("simulate", False))
        _ensure_quota_refresh(str(spec.get("agent") or ""), int(spec.get("quota_probe_secs", 300)))
        clear_idle_secs = float(spec.get("clear_idle_secs", 5.0))
        # Pass session/pane directly — do not re-parse path (breaks names with '_').
        state = query_monitor_socket(self.session, self.pane).get("state", "")
        if self.initial_comms:
            # Backlog from before a worker restart: never type into a working pane; the idle path delivers it later.
            if state != "working":
                _drain_comms(self.session, target, self.pane, simulate=simulate, spec=spec,
                             idle_secs=0.0, clear_idle_secs=clear_idle_secs)
            self.initial_comms = False
        long_prompt = str(spec.get("long_prompt") or ""); short_prompt = str(spec.get("short_prompt") or long_prompt)
        if state == "idle":
            if not self.idle_since: self.idle_since = now_f
        else:
            self.idle_since = 0.0
        if state in ("idle", ""): self.nonidle_since = 0
        elif not self.nonidle_since: self.nonidle_since = now
        force_at = self.nonidle_since + int(spec.get("max_nonidle_secs", 1800)) if long_prompt and self.nonidle_since else 0
        if state == "idle":
            _drain_comms(self.session, target, self.pane, simulate=simulate, spec=spec,
                         claim_any_message=True,
                         idle_secs=now_f - self.idle_since,
                         clear_idle_secs=clear_idle_secs)
            if long_prompt or short_prompt:
                self._quota(spec, now_f)
                if not self.next_nudge_at:
                    msg, reason, etype = long_prompt, "startup", "babysit_startup"
                elif now >= self.next_nudge_at:
                    msg, reason, etype = short_prompt, "idle", "babysit"
                    if int(spec.get("clear_every") or 0) and self.nudge_count and self.nudge_count % int(spec["clear_every"]) == 0:
                        _log_nudge(self.session, target, "clear", "/clear")
                        _deliver(self.session, target, self.pane, "/clear", "clear", spec.get("via_log", True), simulate)
                        _log_nudge(self.session, target, "restore", long_prompt)
                        _deliver(self.session, target, self.pane, long_prompt, "babysit_restore", spec.get("via_log", True), simulate)
                        msg = ""
                else:
                    msg = ""
                if msg:
                    _log_nudge(self.session, target, reason, msg)
                    _deliver(self.session, target, self.pane, msg, etype, spec.get("via_log", True), simulate)
                if msg or (self.next_nudge_at and now >= self.next_nudge_at):
                    self.pct_at_nudge = self.current_pct; self.nudge_sent_ts = now_f; self.nudge_count += 1
                    self.next_nudge_at = now + self._next_wait(spec, now_f)
                ema = {"mu": round(self.mu, 3), "sigma": round(self.sigma, 3), "nudge_count": self.nudge_count}
                _write_state(self.state_file, target, interval, state, "idle_nudge" if long_prompt else "comms_idle",
                             now if long_prompt else 0, 0, now + poll, 0, self.next_nudge_at, ema)
            else:
                _write_state(self.state_file, target, interval, state, "comms_idle", now, 0, now + poll, 0)
            return
        if force_at and now >= force_at:
            _log_nudge(self.session, target, f"forced_{state or 'unknown'}", short_prompt)
            _deliver(self.session, target, self.pane, short_prompt, "babysit_forced", spec.get("via_log", True), simulate)
            self.nonidle_since = now; self.nudge_count += 1; self.next_nudge_at = now + interval
        _write_state(self.state_file, target, interval, state, f"wait_{state or 'unknown'}", 0,
                     self.nonidle_since, now + poll, force_at, self.next_nudge_at)


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: pane_worker.py <session-or-target> [interval] [long] [short]", file=sys.stderr); return 2
    target = _normalise_target(sys.argv[1]); session, pane = target.split(":", 1)
    interval = int(sys.argv[2]) if len(sys.argv) > 2 else 60
    long = sys.argv[3] if len(sys.argv) > 3 else "Please continue."
    short = sys.argv[4] if len(sys.argv) > 4 else long
    worker = PaneWorker(session, pane, os.environ.get("BABYSIT_STATE_FILE"))
    spec = {"target": target, "interval_secs": interval, "long_prompt": long, "short_prompt": short,
            "clear_every": int(os.environ.get("BABYSIT_CLEAR_EVERY", 0)), "agent": os.environ.get("BABYSIT_AGENT", ""),
            "monitor": os.environ.get("BABYSIT_MONITOR", "1") == "1",
            "quota_probe_secs": int(os.environ.get("BABYSIT_STATS_EVERY", 300)),
            "ema_alpha": float(os.environ.get("BABYSIT_EMA_ALPHA", .30)), "ema_safety": float(os.environ.get("BABYSIT_EMA_SAFETY", .92)),
            "ema_k_var": float(os.environ.get("BABYSIT_EMA_K_VAR", 0)), "ema_warmup": int(os.environ.get("BABYSIT_EMA_WARMUP", 3)),
            "ema_min_wait": int(os.environ.get("BABYSIT_EMA_MIN_WAIT", 30)), "ema_max_wait": int(os.environ.get("BABYSIT_EMA_MAX_WAIT", 1200)),
            "max_nonidle_secs": int(os.environ.get("BABYSIT_MAX_NONIDLE_SECS", 1800))}
    spec_path = None
    if worker.state_file:
        state_path = Path(worker.state_file)
        spec_path = state_path.with_name(state_path.name.replace(".state.json", ".json"))
    spec_cache = None
    while True:
        if spec_path:
            loaded, spec_cache = load_spec(spec_path, spec_cache)
            if loaded is not None:
                spec = {**spec, **loaded}
        worker.tick(spec); time.sleep(1)


if __name__ == "__main__": raise SystemExit(main())
