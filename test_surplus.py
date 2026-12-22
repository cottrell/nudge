import csv
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).parent
sys.path.insert(0, str(ROOT / "swarm"))
import quota_surplus as qs  # noqa: E402
import surplus_wake as sw  # noqa: E402

FIX = ROOT / "fixtures" / "quota_claude_2026-12-04_10.csv"


def rows():
    with FIX.open() as f:
        return [(int(r["sampled_at"]), r["quota_label"], float(r["pct_remaining"]), int(r["reset_ts"]))
                for r in csv.DictReader(f)]


def ts(s):
    return datetime.fromisoformat(s).timestamp()


def test_learn_k_claude_close_to_measured():
    k, used = qs.learn_k(rows(), "weekly", "session", now=ts("2026-12-10T23:00"))
    assert used >= 2 and 10 <= k <= 15


def test_learn_k_ignores_future_rows():
    k, used = qs.learn_k(rows(), "weekly", "session", now=ts("2026-12-05T00:00"))
    assert k is None and used < 2


def test_ceiling_counts_windows_to_reset():
    now = ts("2026-12-10T00:00")
    reset = now + 10 * 3600
    # current window ends in 1h with 50% left: time caps it at 1h/5h; then 9h = 1.8 windows
    c = qs.ceiling(now, 10.0, 5.0, 50.0, int(now + 3600), int(reset))
    assert abs(c - (2 + 18)) < 1e-6
    assert qs.ceiling(reset + 1, 10.0, 5.0, 50.0, 0, int(reset)) == 0
    # week ends in 1s: current window headroom is capped by time
    assert qs.ceiling(now, 10.0, 5.0, 100.0, int(now + 3600), int(now + 1)) < 0.01


def test_missing_short_limit():
    now = ts("2026-12-10T00:00")
    wk = {"label": "weekly", "pct": 50, "reset_ts": int(now + 3600)}
    (c,) = qs.surplus_for("claude", [wk], [], qs.Knobs(), now=now)
    assert c.state != "UNKNOWN" and c.short_pct == 100 and "assumed unstarted" in " ".join(c.notes)
    (a,) = qs.surplus_for("agy", [dict(wk, label="argon_weekly")], [], qs.Knobs(), now=now)
    assert a.state == "OK" and a.family == "argon"
    (g,) = qs.surplus_for("agy", [dict(wk, label="gemini_weekly")], [], qs.Knobs(), now=now)
    assert g.state == "UNKNOWN"


def test_replay_dec_trips_risk_before_idle_and_lost_by_dec10_05():
    out = [(t, s) for t, s in qs.replay(rows(), "claude", qs.Knobs()) if t >= ts("2026-12-08T00:00")]
    first_risk = next(t for t, s in out if s.state in ("RISK", "LOST"))
    first_lost = next(t for t, s in out if s.state == "LOST")
    assert first_risk <= ts("2026-12-09T09:40")  # before the idle stretch began
    assert first_lost <= ts("2026-12-10T05:30")
    assert all(s.state == "OK" for t, s in out if t < ts("2026-12-09T00:00"))


def test_no_short_window_never_lost():
    lim = [{"label": "weekly", "pct": 99, "reset_ts": int(ts("2026-12-16T05:00"))}]
    (s,) = qs.surplus_for("grok", lim, [], qs.Knobs(), now=ts("2026-12-15T20:00"))
    assert s.state == "OK" and s.ceiling_now is None


def test_agy_pairs_by_family():
    now = ts("2026-12-10T00:00")
    lim = [{"label": "gemini_weekly", "pct": 90, "reset_ts": int(now + 6 * 3600)},
           {"label": "gemini_five_hour", "pct": 100, "reset_ts": 0},
           {"label": "claude_gpt_weekly", "pct": 100, "reset_ts": 0}]
    res = {s.family: s for s in qs.surplus_for("agy", lim, [], qs.Knobs(), now=now)}
    assert res["gemini"].state == "LOST" and res["claude_gpt"].state == "UNKNOWN"


def _cfg(tmp_path, panes, extra="", surplus_enabled=True):
    p = tmp_path / "c.yaml"
    if surplus_enabled and "surplus:" not in extra:
        extra = "surplus:\n  enabled: true\n" + extra
    p.write_text("session_name: t\n" + extra)
    return SimpleNamespace(path=p, session_name="t", panes=[
        SimpleNamespace(pane=pn, agent=a, command=c, monitor=True, comms=True) for pn, a, c in panes])


def _risk(provider="claude", family=None, state="RISK"):
    return qs.Surplus(provider=provider, family=family or provider, state=state, weekly_left=60,
                      ceiling_now=50, ceiling_lead=40, k=12.5, k_source="t", window_h=5,
                      hours_to_reset=10, deadline_ts=0, weekly_reset_ts=int(ts("2026-12-11T05:00")))


def test_tick_wakes_idle_once_and_pings_once(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "filler_tasks", lambda cfg: [])
    cfg = _cfg(tmp_path, [("0.0", "claude", "claude"), ("0.1", "claude", "claude"),
                          ("0.2", "codex", "codex"), ("0.3", "claude", "claude")])
    sent, pinged = [], []
    kw = dict(compute=lambda provs: [_risk(), _risk("codex", state="OK")],
              monitor=lambda p: "working" if p == "0.1" else "idle", pending=lambda p: False,
              send=lambda p, m: sent.append((p, m)), ping=pinged.append, busy_panes=lambda: {"0.3"})
    state = {}
    acts = sw.tick(cfg, state, 1000.0, **kw)
    assert [a["pane"] for a in acts] == ["0.0"]
    assert "quota surplus" in sent[0][1] and "commit" in sent[0][1]
    assert len(pinged) == 1
    assert sw.tick(cfg, state, 1500.0, **kw) == []  # cooldown
    assert [a["pane"] for a in sw.tick(cfg, state, 1000.0 + 1801, **kw)] == ["0.0"]


def test_filler_rotates_per_pane_when_panes_equal_items(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "filler_tasks", lambda cfg: [])
    n = len(sw.FILLER)
    cfg = _cfg(tmp_path, [(f"0.{i}", "claude", "claude") for i in range(n)])
    got = {f"0.{i}": [] for i in range(n)}
    kw = dict(compute=lambda provs: [_risk()], monitor=lambda p: "idle", pending=lambda p: False,
              send=lambda p, m: got[p].append(next(f for f in sw.FILLER if f in m)), ping=lambda s: None)
    state = {}
    for rnd in range(n):
        sw.tick(cfg, state, 1000.0 + 2000 * rnd, **kw)
        assert len({v[-1] for v in got.values()}) == n
    assert all(set(v) == set(sw.FILLER) for v in got.values())


def test_filler_from_config(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "filler_tasks", lambda cfg: [])
    cfg = _cfg(tmp_path, [("0.0", "claude", "claude")], "surplus:\n  enabled: true\n  filler: ['hunt bugs.', 'add tests']\n")
    sent = []
    kw = dict(compute=lambda provs: [_risk()], monitor=lambda p: "idle", pending=lambda p: False,
              send=lambda p, m: sent.append(m), ping=lambda s: None)
    state = {}
    for t in (1000.0, 3000.0, 5000.0):
        sw.tick(cfg, state, t, **kw)
    assert ["hunt bugs." in m for m in sent] == [True, False, True]
    assert "add tests." in sent[1] and "bugs.." not in sent[0]
    for bad in (None, [], "text", [1, " "]):
        assert sw.filler_items({"filler": bad}) == sw.FILLER


def test_tick_agy_family_and_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "filler_tasks", lambda cfg: ["TASK-1 - x"])
    cfg = _cfg(tmp_path, [("0.0", "antigravity", "agy --model gemini-4"),
                          ("0.1", "antigravity", "agy --model claude-opus")])
    sent = []
    kw = dict(compute=lambda provs: [_risk("agy", "gemini")], monitor=lambda p: "idle",
              pending=lambda p: False, send=lambda p, m: sent.append((p, m)), ping=lambda s: None)
    assert [a["pane"] for a in sw.tick(cfg, {}, 1000.0, **kw)] == ["0.0"]
    assert "TASK-1" in sent[0][1]
    off = _cfg(tmp_path, [("0.0", "claude", "claude")], "surplus:\n  enabled: false\n")
    assert sw.tick(off, {}, 1000.0, **kw) == []


def test_ping_once_per_episode(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "PING_DIR", tmp_path / "p")
    monkeypatch.delenv("AISWARM_ALERT_CMD", raising=False)
    calls = []
    monkeypatch.setattr(sw.subprocess, "run", lambda *a, **k: calls.append((a, k)))
    cfg = SimpleNamespace(session_name="t")
    # Unset alert_command is a no-op and does not create a dedup marker.
    assert sw._ping_once(cfg, _risk()) is False
    assert calls == []
    cmd = "my-alert -t {title} {message}"
    assert sw._ping_once(cfg, _risk(), cmd) is True
    assert sw._ping_once(cfg, _risk(), cmd) is False
    assert sw._ping_once(cfg, _risk(state="LOST"), cmd) is False  # same episode
    for d in (42, 1800, -1800):
        drift = _risk(); drift.weekly_reset_ts += d
        assert sw._ping_once(cfg, drift, cmd) is False
    assert len(calls) == 1
    argv, kwargs = calls[0]
    assert argv[0][:3] == ["my-alert", "-t", "t surplus-wake"]
    assert kwargs["env"]["AISWARM_ALERT_TITLE"] == "t surplus-wake"


def test_settings_merges_user_and_repo_config(tmp_path, monkeypatch):
    user_cfg = tmp_path / "user.yaml"
    repo_cfg = tmp_path / "repo.yaml"
    user_cfg.write_text("surplus:\n  alert_command: 'notify {title} {message}'\n  lead_h: 6\n")
    repo_cfg.write_text("surplus:\n  lead_h: 4\n")
    monkeypatch.setenv("AISWARM_USER_CONFIG", str(user_cfg))
    monkeypatch.delenv("AISWARM_ALERT_CMD", raising=False)
    st = sw.settings(SimpleNamespace(path=repo_cfg))
    assert st["alert_command"] == "notify {title} {message}"
    assert st["lead_h"] == 4


def test_ping_failure_does_not_block_wake(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "filler_tasks", lambda cfg: ["TASK-1 - a"])
    cfg = _cfg(tmp_path, [("0.0", "claude", "claude"), ("0.1", "claude", "claude")])
    sent = []
    def boom(s): raise RuntimeError("x")
    acts = sw.tick(cfg, {}, 1000.0, compute=lambda p: [_risk()], monitor=lambda p: "idle",
                   pending=lambda p: False, send=lambda p, m: sent.append((p, m)), ping=boom)
    assert len(acts) == 2
    assert "TASK-1" in sent[0][1] and "TASK-1" not in sent[1][1]  # distinct filler per pane


def test_no_wake_when_short_window_exhausted(tmp_path, monkeypatch):
    monkeypatch.setattr(sw, "filler_tasks", lambda cfg: [])
    cfg = _cfg(tmp_path, [("0.0", "claude", "claude")])
    r = _risk(state="LOST"); r.short_pct, r.short_reset_ts = 0, 2000
    kw = dict(compute=lambda p: [r], monitor=lambda p: "idle",
              pending=lambda p: False, send=lambda p, m: None, ping=lambda s: None)
    assert sw.tick(cfg, {}, 1000.0, **kw) == []
    assert len(sw.tick(cfg, {}, 2001.0, **kw)) == 1  # stale 0% sample: window already reset
    r.short_reset_ts = 0
    assert sw.tick(cfg, {}, 1000.0, **kw) == []  # unknown reset: stay blocked
    r.short_pct = 5
    assert len(sw.tick(cfg, {}, 1000.0, **kw)) == 1


def test_has_pending_sees_direct_broadcast_and_any(monkeypatch):
    import random
    import shutil
    import common
    sess = f"surplus-pending-{random.randint(10**6, 10**7)}"
    try:
        common.init_comms_db(sess)
        assert sw.has_pending(sess, "0.0") is False
        common.log_send(sess, "0.1", "other pane")
        assert sw.has_pending(sess, "0.0") is False
        common.log_any(sess, "later", not_before="2099-01-01T00:00:00Z")
        assert sw.has_pending(sess, "0.0") is False  # not due yet
        common.log_broadcast(sess, "all")
        assert sw.has_pending(sess, "0.0") is True
        common.advance_broadcast_cursor(sess, "0.0", 10**6)
        assert sw.has_pending(sess, "0.0") is False
        common.log_any(sess, "anyone")
        assert sw.has_pending(sess, "0.0") is True
        common.log_send(sess, "0.0", "direct")
        assert sw.has_pending(sess, "0.0") is True
    finally:
        shutil.rmtree(common._comms_db_path(sess).parent, ignore_errors=True)


def test_agy_family_shared_helper():
    import common
    assert [common.agy_family(c) for c in ("agy -m gemini-4", "agy -m claude-opus", "agy -m gpt-6", "agy -m argon", "")] == \
        ["gemini", "claude_gpt", "claude_gpt", "argon", "gemini"]
    assert sw.pane_family("claude", "claude") is None


def test_no_wake_when_almost_nothing_burnable(tmp_path, monkeypatch):
    filler_calls = []
    monkeypatch.setattr(sw, "filler_tasks", lambda cfg: filler_calls.append(1) or [])
    cfg = _cfg(tmp_path, [("0.0", "claude", "claude")])
    r = _risk(state="LOST"); r.ceiling_now = 1.0
    pinged = []
    kw = dict(compute=lambda p: [r], monitor=lambda p: "idle",
              pending=lambda p: False, send=lambda p, m: None, ping=pinged.append)
    assert sw.tick(cfg, {}, 1000.0, **kw) == []
    assert pinged == [] and filler_calls == []  # no phone ping or backlog lookup below min_burnable
    r.ceiling_now = 2.5
    assert len(sw.tick(cfg, {}, 1000.0, **kw)) == 1
    assert len(pinged) == 1 and len(filler_calls) == 1
    strict = _cfg(tmp_path, [("0.0", "claude", "claude")], "surplus:\n  min_burnable: 5.0\n")
    assert sw.tick(strict, {}, 1000.0, **kw) == []
    assert len(filler_calls) == 1


def test_filler_tasks_filters_deferred_blocked_and_caps(monkeypatch):
    import tasksctl as tc
    fake_tasks = [
        SimpleNamespace(id="TASK-1", title="deferred", labels=["filler", "after:2099-01-01"]),
        SimpleNamespace(id="TASK-2", title="blocked", labels=["filler"]),
    ] + [SimpleNamespace(id=f"TASK-{i}", title=f"ok-{i}", labels=["filler"]) for i in range(3, 15)]
    monkeypatch.setattr(tc, "_run_backlog", lambda cfg, args: None)
    monkeypatch.setattr(tc, "_json_or_raise", lambda proc, ctx: fake_tasks)
    monkeypatch.setattr(tc, "parse_task_list_json", lambda data: data)
    monkeypatch.setattr(tc, "dependency_gate",
                        lambda cfg, tid, cache=None: SimpleNamespace(blocked=(tid == "TASK-2")))
    out = sw.filler_tasks(SimpleNamespace())
    assert len(out) == 10
    assert out[0] == "TASK-3 - ok-3" and out[-1] == "TASK-12 - ok-12"
    assert all("TASK-1 " not in x and "TASK-2 " not in x for x in out)
    # Errors return [] instead of crashing tick
    monkeypatch.setattr(tc, "_run_backlog", lambda cfg, args: (_ for _ in ()).throw(RuntimeError("boom")))
    assert sw.filler_tasks(SimpleNamespace()) == []


def test_quota_db_shared_and_surplus_main_cli(tmp_path, monkeypatch, capsys):
    import json
    import common
    from usage import quota_tracker
    assert qs.QUOTA_DB == common.QUOTA_DB == quota_tracker.DEFAULT_DB_PATH

    seen = []
    def fake_compute(provs, knobs, db, ttl, force):
        seen.append((provs, db))
        return [_risk("agy", "gemini", state="RISK")]

    monkeypatch.setattr(qs, "compute_all", fake_compute)
    assert qs.main(["antigravity", "--json"]) == 3
    assert seen[-1] == (["agy"], qs.QUOTA_DB)
    data = json.loads(capsys.readouterr().out)
    assert data[0]["provider"] == "agy" and data[0]["family"] == "gemini"

    custom_db = tmp_path / "custom.db"
    monkeypatch.setattr(qs, "compute_all", lambda provs, knobs, db, ttl, force: (
        seen.append((provs, db)) or [_risk("claude", state="OK")]))
    assert qs.main(["claude", "--db", str(custom_db)]) == 0
    assert seen[-1] == (["claude"], custom_db)
    out = capsys.readouterr().out
    assert "PROVIDER" in out and "claude" in out and "OK" in out


def test_compute_all_and_read_rows_missing_db(tmp_path, monkeypatch):
    import time
    missing = tmp_path / "nope.db"
    assert qs.read_rows(missing, "claude") == []
    future = int(time.time()) + 3600
    calls = []
    def fake_usage(provider, ttl=600, force=False):
        calls.append((provider, ttl, force))
        return {"limits": [{"label": "weekly", "pct": 50, "reset_ts": future}]}
    monkeypatch.setattr(qs, "get_cached_provider_usage", fake_usage)
    res = qs.compute_all(["grok"], qs.Knobs(), missing, ttl=120, force=True)
    assert calls == [("grok", 120, True)]
    assert len(res) == 1 and res[0].provider == "grok" and res[0].state == "OK"


def test_surplus_display_name_and_to_dict():
    c = _risk("claude")
    g = _risk("agy", "gemini")
    assert c.display_name == "claude"
    assert g.display_name == "agy/gemini"
    d = g.to_dict()
    assert "display_name" not in d and d["provider"] == "agy" and d["family"] == "gemini"


def test_format_inline():
    base = dict(k=12.5, k_source="default", window_h=5.0, hours_to_reset=20.0,
                deadline_ts=1700000000, weekly_reset_ts=1700100000)
    ok = qs.Surplus(provider="claude", family="claude", state="OK", weekly_left=60.0,
                    ceiling_now=200.0, ceiling_lead=180.0, **base)
    risk = qs.Surplus(provider="agy", family="gemini", state="RISK", weekly_left=38.0,
                      ceiling_now=42.0, ceiling_lead=30.0, **base)
    lost = qs.Surplus(provider="codex", family="codex", state="LOST", weekly_left=40.0,
                      ceiling_now=31.0, ceiling_lead=20.0, **base)
    unk = qs.Surplus(provider="grok", family="grok", state="OK", weekly_left=0.0,
                     ceiling_now=None, ceiling_lead=None, **base)
    lines = qs.format_inline([ok, risk, lost, unk])
    assert len(lines) == 3
    assert lines[0].startswith("surplus: OK (burnable 200%, start by ")
    assert lines[1].startswith("surplus [gemini]: RISK (burnable 42% vs 38% left, start by ")
    assert lines[2] == "surplus: LOST (~9% unspendable; burnable 31% vs 40% left)"


def test_provider_early_reset_buffer_and_isolation():
    now = ts("2026-12-19T12:00+00:00")
    reset = int(now + 80 * 3600)
    lim = [{"label": "weekly", "pct": 80, "reset_ts": reset},
           {"label": "5h", "pct": 100, "reset_ts": int(now + 5 * 3600)}]
    knobs = qs.Knobs(providers={"codex": qs.ProviderOverride(early_reset_buffer_h=72)})
    (codex,) = qs.surplus_for("codex", lim, [], knobs, now=now)
    assert codex.state == "LOST"
    assert codex.hours_to_reset == 8.0
    assert any("early-reset buffer" in n for n in codex.notes)
    # Claude is untouched by codex override
    lim_c = [{"label": "weekly", "pct": 80, "reset_ts": reset},
             {"label": "session", "pct": 100, "reset_ts": int(now + 5 * 3600)}]
    (claude,) = qs.surplus_for("claude", lim_c, [], knobs, now=now)
    assert claude.state == "OK" and claude.hours_to_reset == 80.0
    # Buffer exceeding remaining time -> LOST (not UNKNOWN)
    knobs_big = qs.Knobs(providers={"codex": qs.ProviderOverride(early_reset_buffer_h=96)})
    (codex_past,) = qs.surplus_for("codex", lim, [], knobs_big, now=now)
    assert codex_past.state == "LOST" and codex_past.ceiling_now == 0.0


def test_provider_reset_before_override_and_expiry():
    now = ts("2026-12-25T12:00+00:00")
    reset = int(now + 120 * 3600)
    lim = [{"label": "weekly", "pct": 80, "reset_ts": reset},
           {"label": "5h", "pct": 100, "reset_ts": int(now + 5 * 3600)}]
    # Future reset_before (12h away) forces LOST
    rb = qs.parse_reset_before("2026-12-26T00:00Z")
    knobs = qs.Knobs(providers={"codex": qs.ProviderOverride(reset_before=rb)})
    (s,) = qs.surplus_for("codex", lim, [], knobs, now=now)
    assert s.state == "LOST" and s.weekly_reset_ts == rb
    assert any("reset override" in n for n in s.notes)
    # Expired reset_before is ignored
    after = ts("2026-12-26T01:00+00:00")
    lim2 = [{"label": "weekly", "pct": 80, "reset_ts": int(after + 120 * 3600)},
            {"label": "5h", "pct": 100, "reset_ts": int(after + 5 * 3600)}]
    (s2,) = qs.surplus_for("codex", lim2, [], knobs, now=after)
    assert s2.state == "OK" and s2.weekly_reset_ts == int(after + 120 * 3600)


def test_load_surplus_config_merges_providers(tmp_path, monkeypatch):
    user_cfg = tmp_path / "user.yaml"
    repo_cfg = tmp_path / "repo.yaml"
    user_cfg.write_text(
        "surplus:\n"
        "  lead_h: 6\n"
        "  providers:\n"
        "    codex:\n"
        "      early_reset_buffer_h: 72\n"
        "      reset_before: '2026-12-26T00:00Z'\n"
    )
    repo_cfg.write_text(
        "surplus:\n"
        "  providers:\n"
        "    agy:\n"
        "      early_reset_buffer_h: 24\n"
    )
    monkeypatch.setenv("AISWARM_USER_CONFIG", str(user_cfg))
    loaded = qs.load_surplus_config(repo_cfg)
    knobs = qs.knobs_from_config(loaded)
    assert knobs.lead_h == 6.0
    assert knobs.providers["codex"].early_reset_buffer_h == 72.0
    assert knobs.providers["codex"].reset_before == qs.parse_reset_before("2026-12-26T00:00Z")
    assert knobs.providers["agy"].early_reset_buffer_h == 24.0


def test_empty_queue_surplus_alert_rate_limit_and_reset(tmp_path):
    cfg = _cfg(tmp_path, [("0.0", "claude", "claude"), ("0.1", "claude", "claude")])
    cfg.panes[0].tasks_enabled = True
    cfg.panes[1].tasks_enabled = False  # interactive pane
    alerts = []
    st = dict(sw.DEFAULTS, alert_command="echo {title} {message}", empty_queue_alert_cooldown_secs=43200)
    state = {}
    res = [_risk("claude", state="RISK")]
    # Fires when queue empty, RISK, and tasks-enabled pane is idle
    fired = sw.check_empty_queue_alerts(
        cfg, res, state, 1000.0, st=st, busy=set(),
        monitor=lambda p: "idle", pending=lambda p: False,
        queue_counts=lambda c: (0, 3), alert_fn=lambda t, m: alerts.append((t, m)),
    )
    assert len(fired) == 1
    assert "3 auto-proposed waiting" in alerts[0][1]
    assert "claude" in alerts[0][1]
    # Rate-limited within 12h
    fired2 = sw.check_empty_queue_alerts(
        cfg, res, state, 1000.0 + 3600, st=st, busy=set(),
        monitor=lambda p: "idle", pending=lambda p: False,
        queue_counts=lambda c: (0, 3), alert_fn=lambda t, m: alerts.append((t, m)),
    )
    assert fired2 == []
    # Claiming a task resets cooldown; next empty-queue check can alert again
    sw.check_empty_queue_alerts(
        cfg, res, state, 1000.0 + 3700, st=st, busy={"0.0"},
        monitor=lambda p: "working", pending=lambda p: False,
        queue_counts=lambda c: (0, 2), alert_fn=lambda t, m: alerts.append((t, m)),
    )
    fired3 = sw.check_empty_queue_alerts(
        cfg, res, state, 1000.0 + 3800, st=st, busy=set(),
        monitor=lambda p: "idle", pending=lambda p: False,
        queue_counts=lambda c: (0, 2), alert_fn=lambda t, m: alerts.append((t, m)),
    )
    assert len(fired3) == 1


def test_dynamic_babysit_ranks_surplus_honors_categories_and_clears(tmp_path):
    import dynamic_babysit as db
    cfg = _cfg(tmp_path, [
        ("0.0", "claude", "claude"),
        ("0.1", "codex", "codex"),
        ("0.6", "codex", "codex"),
        ("0.8", "agy", "agy --model gemini-4"),
    ], extra=(
        "dynamic_babysit:\n"
        "  enabled: true\n"
        "  interval_secs: 7200\n"
        "  categories: [light]\n"
        "  fallback_pane: '0.8'\n"
        "  clear_before: true\n"
        "  gate_cmd: quota-gate\n"
        "  prompt: 'scout for work'\n"
    ))
    cfg.panes[0].tasks_enabled, cfg.panes[0].categories = True, ("light",)
    cfg.panes[1].tasks_enabled, cfg.panes[1].categories = True, ("light",)
    cfg.panes[2].tasks_enabled, cfg.panes[2].categories = False, ("light",)  # interactive: must be excluded
    cfg.panes[3].tasks_enabled, cfg.panes[3].categories = True, ("light",)

    codex_ov = qs.Surplus(provider="codex", family="codex", state="RISK", weekly_left=80,
                          ceiling_now=60, ceiling_lead=40, k=12.5, k_source="t", window_h=5,
                          hours_to_reset=12, deadline_ts=0, weekly_reset_ts=int(ts("2026-12-26T00:00+00:00")),
                          notes=["reset override Sat 00:00"])
    claude_ok = qs.Surplus(provider="claude", family="claude", state="OK", weekly_left=50,
                           ceiling_now=100, ceiling_lead=80, k=12.5, k_source="t", window_h=5,
                           hours_to_reset=50, deadline_ts=0, weekly_reset_ts=int(ts("2026-12-26T00:00+00:00")))
    sent = []
    state = {}
    acts = db.tick(
        cfg, state, 10000.0,
        compute=lambda provs: [claude_ok, codex_ov],
        busy_panes=set(), monitor=lambda p: "idle", pending=lambda p: False,
        send=lambda p, m: sent.append((p, m)),
        gate_fn=lambda a: a == "codex",
    )
    assert acts == [{"job": "job-0", "pane": "0.1", "reason": "surplus"}]
    assert sent == [("0.1", "/clear"), ("0.1", "scout for work")]
    # Within interval -> no-op
    assert db.tick(cfg, state, 11000.0, compute=lambda provs: [claude_ok, codex_ov],
                   busy_panes=set(), monitor=lambda p: "idle", pending=lambda p: False,
                   send=lambda p, m: sent.append((p, m)), gate_fn=lambda a: True) == []
    # When all gated -> falls back to fallback_pane 0.8
    acts2 = db.tick(
        cfg, state, 20000.0,
        compute=lambda provs: [claude_ok, codex_ov],
        busy_panes=set(), monitor=lambda p: "idle", pending=lambda p: False,
        send=lambda p, m: sent.append((p, m)),
        gate_fn=lambda a: False,
    )
    assert acts2 == [{"job": "job-0", "pane": "0.8", "reason": "fallback"}]


def test_banked_resets_forces_risk_immediately_and_auto_expires(tmp_path, monkeypatch):
    user_cfg = tmp_path / "user.yaml"
    user_cfg.write_text(
        "surplus:\n"
        "  providers:\n"
        "    codex:\n"
        "      banked_resets:\n"
        "        - expires_at: '2026-12-26T06:02Z'\n"
    )
    monkeypatch.setenv("AISWARM_USER_CONFIG", str(user_cfg))
    knobs = qs.knobs_from_config(qs.load_surplus_config(tmp_path / "none.yaml"))
    now = ts("2026-12-19T12:00+00:00")
    # Even with 150h left on weekly reset, banked_resets forces RISK immediately
    lim = [{"label": "weekly", "pct": 80, "reset_ts": int(now + 150 * 3600)},
           {"label": "5h", "pct": 100, "reset_ts": int(now + 5 * 3600)}]
    (s,) = qs.surplus_for("codex", lim, [], knobs, now=now)
    assert s.state == "RISK"
    assert any("banked reset x1" in n for n in s.notes)
    # After expiry, banked reset is ignored and state returns to OK
    after = ts("2026-12-26T07:00+00:00")
    lim2 = [{"label": "weekly", "pct": 80, "reset_ts": int(after + 150 * 3600)},
            {"label": "5h", "pct": 100, "reset_ts": int(after + 5 * 3600)}]
    (s2,) = qs.surplus_for("codex", lim2, [], knobs, now=after)
    assert s2.state == "OK"
    # At 0% weekly_left, banked reset does not force RISK
    lim3 = [{"label": "weekly", "pct": 0, "reset_ts": int(now + 150 * 3600)},
            {"label": "5h", "pct": 100, "reset_ts": int(now + 5 * 3600)}]
    (s3,) = qs.surplus_for("codex", lim3, [], knobs, now=now)
    assert s3.state == "OK"
    # Malformed expires_at is ignored; omitted, empty, or 0 means no expiry (per docs/quota.md)
    assert qs._parse_banked_resets([{"expires_at": "not-a-date"}]) == ()
    assert qs._parse_banked_resets([{"expires_at": ""}, {"expires_at": 0}, {}]) == (0, 0, 0)


def test_dynamic_babysit_skips_exhausted_short_window_and_avoids_pane_collision(tmp_path):
    import dynamic_babysit as db
    (tmp_path / "scout.md").write_text("run scout pass\n")
    cfg = _cfg(tmp_path, [
        ("0.0", "codex", "codex"),
        ("0.1", "claude", "claude"),
    ], extra=(
        "dynamic_babysit:\n"
        "  - name: first\n"
        "    interval_secs: 3600\n"
        "    clear_before: false\n"
        "    prompt_file: scout.md\n"
        "  - name: second\n"
        "    interval_secs: 3600\n"
        "    clear_before: false\n"
        "    prompt: 'second job'\n"
    ))
    for p in cfg.panes:
        p.tasks_enabled = True

    now = 10000.0
    codex_exhausted = qs.Surplus(
        provider="codex", family="codex", state="RISK", weekly_left=90,
        ceiling_now=80, ceiling_lead=60, k=12.5, k_source="t", window_h=5,
        hours_to_reset=12, deadline_ts=0, weekly_reset_ts=int(now + 12 * 3600),
        short_pct=0, short_reset_ts=int(now + 3600),
        notes=["banked reset x1 (expires Sat 06:02; burn ASAP to redeem)"],
    )
    claude_ok = qs.Surplus(
        provider="claude", family="claude", state="OK", weekly_left=50,
        ceiling_now=100, ceiling_lead=80, k=12.5, k_source="t", window_h=5,
        hours_to_reset=50, deadline_ts=0, weekly_reset_ts=int(now + 50 * 3600),
        short_pct=80, short_reset_ts=int(now + 3600),
    )
    sent = []
    state = {}
    # codex short window is 0% (future reset) -> skipped; first job takes 0.1, second job has no pane left
    acts = db.tick(
        cfg, state, now,
        compute=lambda provs: [codex_exhausted, claude_ok],
        busy_panes=set(), monitor=lambda p: "idle", pending=lambda p: False,
        send=lambda p, m: sent.append((p, m)),
    )
    assert acts == [{"job": "first", "pane": "0.1", "reason": "surplus"}]
    assert sent == [("0.1", "run scout pass")]

    # Once codex short_reset_ts has passed, codex is eligible and banked reset outranks claude
    codex_ready = qs.Surplus(
        **{**codex_exhausted.__dict__, "short_reset_ts": int(now - 60)}
    )
    sent.clear()
    acts2 = db.tick(
        cfg, {}, now,
        compute=lambda provs: [codex_ready, claude_ok],
        busy_panes=set(), monitor=lambda p: "idle", pending=lambda p: False,
        send=lambda p, m: sent.append((p, m)),
    )
    assert acts2 == [
        {"job": "first", "pane": "0.0", "reason": "surplus"},
        {"job": "second", "pane": "0.1", "reason": "surplus"},
    ]
    assert sent == [("0.0", "run scout pass"), ("0.1", "second job")]


def test_short_window_exhausted_branches():
    now = 10000.0
    base = dict(provider="codex", family="codex", state="RISK", weekly_left=50,
                ceiling_now=40, ceiling_lead=30, k=12.5, k_source="t", window_h=5,
                hours_to_reset=12, deadline_ts=0, weekly_reset_ts=int(now + 12 * 3600))
    assert not qs.Surplus(**base, short_pct=None, short_reset_ts=0).short_window_exhausted(now)
    assert not qs.Surplus(**base, short_pct=5, short_reset_ts=int(now + 60)).short_window_exhausted(now)
    assert qs.Surplus(**base, short_pct=0, short_reset_ts=0).short_window_exhausted(now)
    assert qs.Surplus(**base, short_pct=0, short_reset_ts=int(now + 60)).short_window_exhausted(now)
    assert not qs.Surplus(**base, short_pct=0, short_reset_ts=int(now)).short_window_exhausted(now)
    assert not qs.Surplus(**base, short_pct=0, short_reset_ts=int(now - 1)).short_window_exhausted(now)


def test_surplus_default_disabled_and_config_local_override(tmp_path, monkeypatch):
    monkeypatch.setenv("AISWARM_USER_CONFIG", str(tmp_path / "no-user.yaml"))
    monkeypatch.setattr(sw, "filler_tasks", lambda cfg: [])
    cfg = _cfg(tmp_path, [("0.0", "claude", "claude")], surplus_enabled=False)
    kw = dict(compute=lambda provs: [_risk()], monitor=lambda p: "idle",
              pending=lambda p: False, send=lambda p, m: None, ping=lambda s: None)
    # Off by default
    assert sw.settings(cfg)["enabled"] is False
    assert sw.tick(cfg, {}, 1000.0, **kw) == []
    # Gitignored sibling config.local.yaml opts in per-repo/per-host
    (tmp_path / "config.local.yaml").write_text("surplus:\n  enabled: true\n")
    assert sw.settings(cfg)["enabled"] is True
    assert [a["pane"] for a in sw.tick(cfg, {}, 1000.0, **kw)] == ["0.0"]
