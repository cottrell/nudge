#!/usr/bin/env python3
"""One multiplexing process per swarm; pane semantics live in PaneWorker."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "swarm"))
from common import babysit_runtime_paths, load_config  # noqa: E402
from pane_worker import PaneWorker, load_spec  # noqa: E402


def pane_spec(cfg, pane: str, cache: dict | None = None) -> dict | None:
    paths = babysit_runtime_paths(cfg, pane)
    path = Path(paths["spec"])
    cached = cache.get(pane) if cache is not None else None
    spec, current = load_spec(path, cached)
    if cache is not None:
        if current is None:
            cache.pop(pane, None)
        else:
            cache[pane] = current
    if spec is not None:
        spec = {**spec, "state_file": paths["state"]}
    return spec


def expire_timed_groups(cfg, now: float | None = None) -> None:
    try:
        from babysitctl import expire_if_due as expire_babysit
        from tasksctl import expire_if_due as expire_tasks
    except ImportError:
        from babysitctl import expire_if_due as expire_babysit
        from tasksctl import expire_if_due as expire_tasks
    expire_babysit(cfg, now)
    expire_tasks(cfg, now)


def tasks_enabled(cfg, now: float | None = None) -> bool:
    try:
        from tasksctl import is_group_enabled
    except ImportError:
        from tasksctl import is_group_enabled
    return is_group_enabled(cfg, now)


def _surplus_tick(cfg, state: dict) -> None:
    try:
        import surplus_wake
        import dynamic_babysit
        from tasksctl import load_state
        busy = lambda: set((load_state(cfg).get("assignments") or {}).keys())
        surplus_wake.tick(cfg, state, busy_panes=busy)
        dynamic_babysit.tick(cfg, state.setdefault("dynamic_babysit", {}), busy_panes=busy)
    except Exception as exc:
        print(f"surplus wake error: {exc}", flush=True)


def _tick_pane(pane: str, worker: PaneWorker, spec: dict, now: float) -> None:
    try:
        worker.tick(spec, now)
    except Exception as exc:
        print(f"pane {pane} error: {exc}", flush=True)


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: session_worker.py <swarm-yaml>", file=sys.stderr)
        return 2
    cfg_path = sys.argv[1]
    cfg = load_config(cfg_path)
    workers = {pane.pane: PaneWorker(cfg.session_name, pane.pane) for pane in cfg.panes}
    spec_cache = {}
    next_tasks = 0.0
    next_surplus = time.time() + 60
    surplus_state: dict = {}
    surplus_thread = None
    config_mtime = Path(cfg_path).stat().st_mtime
    print(f"session worker started: {cfg.session_name} panes={len(workers)}", flush=True)
    with ThreadPoolExecutor(max_workers=32) as pool:
        while True:
            try:
                mtime = Path(cfg_path).stat().st_mtime
                if mtime != config_mtime:
                    cfg = load_config(cfg_path); config_mtime = mtime
                    for pane in cfg.panes:
                        workers.setdefault(pane.pane, PaneWorker(cfg.session_name, pane.pane))
                    for pane in list(workers):
                        if pane not in {p.pane for p in cfg.panes}:
                            workers.pop(pane)
                            spec_cache.pop(pane, None)
            except OSError:
                pass
            now = time.time()
            expire_timed_groups(cfg, now)
            futs = []
            for pane, worker in workers.items():
                try:
                    spec = pane_spec(cfg, pane, spec_cache)
                except Exception as exc:
                    print(f"pane {pane} error: {exc}", flush=True)
                    continue
                if spec:
                    futs.append(pool.submit(_tick_pane, pane, worker, spec, now))
            for fut in futs:
                fut.result()
            if tasks_enabled(cfg) and now >= next_tasks:
                try:
                    from tasksctl import dispatch_once, save_worker_state
                    dispatch_once(cfg)
                except Exception as exc:
                    print(f"tasks dispatch error: {exc}", flush=True)
                next_tasks = now + cfg.tasks.poll_secs
                try:
                    save_worker_state(cfg, next_tasks)
                except Exception as exc:
                    print(f"tasks heartbeat error: {exc}", flush=True)
            # Quota probes and phone-ping can block for tens of seconds: keep them off the pane loop.
            if now >= next_surplus and not (surplus_thread and surplus_thread.is_alive()):
                next_surplus = now + 600
                try:
                    import surplus_wake
                    next_surplus = now + float(surplus_wake.settings(cfg).get("poll_secs", 600))
                    surplus_thread = threading.Thread(target=_surplus_tick, args=(cfg, surplus_state), daemon=True)
                    surplus_thread.start()
                except Exception as exc:
                    print(f"surplus wake error: {exc}", flush=True)
            time.sleep(1)


if __name__ == "__main__":
    raise SystemExit(main())
