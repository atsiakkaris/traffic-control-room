"""The top strip: who is down now, what is new, what recovered, and feed-wide outages."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "runner"))

import attention
import live_ui


def hist(*flags, days_ago_first=10):
    """History oldest first: 1 = good, 0 = bad, one run per 6 hours ending now."""
    now = datetime.now(timezone.utc)
    n = len(flags)
    return [{"run_at": (now - timedelta(hours=6 * (n - 1 - i))).isoformat(), "status": "working" if f else "failing"}
            for i, f in enumerate(flags)]


def S(group, sid, *flags):
    return {"group_name": group, "sensor_id": sid, "history": hist(*flags)}


def build(sensors, projects=None, bt_now=None, bt_prev=None):
    live = {(s["group_name"], s["sensor_id"]) for s in sensors}
    names = {k: f"{k[0]} {k[1]}" for k in live}
    return attention.build_attention(sensors, live, projects or {}, names, {}, bt_now, bt_prev)


def test_classify_states():
    assert attention.classify(hist(1, 1, 1))["state"] == "up"
    assert attention.classify(hist(1, 1, 0))["new"] is True
    assert attention.classify(hist(1, 0, 0))["new"] is False       # down for a while, not new
    assert attention.classify(hist(0, 0, 1))["recovered"] is True
    assert attention.classify(hist(0, 0, 0))["state"] == "never"
    assert attention.classify(hist(1, 0, 0))["state"] == "down"
    assert attention.classify(hist(0))["new"] is False             # first ever run, down: not "new"


def test_a_nightly_flapper_is_not_new_and_not_recovered():
    nightly = [1, 1, 1, 0] * 5            # fails at the same run every day, fine otherwise
    assert attention.classify(hist(*nightly))["state"] == "down"
    assert attention.classify(hist(*nightly))["new"] is False and attention.classify(hist(*nightly))["flapping"]
    assert attention.classify(hist(*nightly, 1))["recovered"] is False
    assert attention.classify(hist(*([1] * 12), 0))["new"] is True          # a fresh fault still is
    assert attention.classify(hist(*([1] * 10), 0, 1, 1, 1, 0))["new"] is True   # one earlier blip is not a pattern


def test_sensors_and_paths_are_counted_separately():
    r = build([S("VMS", "1", 1, 1), S("VMS", "2", 1, 0), S("Bluetooth Paths", "7", 1, 1), S("Bluetooth Paths", "8", 0, 0)])
    assert [u["id"] for u in r["sensors"]["down"]] == ["2"] and [u["id"] for u in r["sensors"]["new"]] == ["2"]
    assert [u["id"] for u in r["paths"]["down"]] == ["8"] and [u["id"] for u in r["paths"]["never"]] == ["8"]
    assert r["sensors"]["total"] == 2 and r["paths"]["total"] == 2


def test_awaiting_power_and_retired_sensors_are_left_out():
    sensors = [S("VMS", "1", 1, 0), S("VMS", "2", 0, 0), S("VMS", "3", 0, 0)]
    live = {("VMS", "1"), ("VMS", "2")}                              # 3 is retired (not active any more)
    projects = {"VMS": {"2": {"project": "X", "commissioning": "not_electrified"}}}
    r = attention.build_attention(sensors, live, projects, {})
    assert [u["id"] for u in r["sensors"]["down"]] == ["1"]
    assert r["sensors"]["total"] == 1


def test_a_feed_wide_outage_is_one_line_and_not_counted():
    sensors = [S("Traffic Detection", str(i), 0, 0, 0) for i in range(20)] + [S("VMS", "1", 1, 0)]
    r = build(sensors)
    assert [f["group"] for f in r["feeds"]] == ["Traffic Detection"]
    assert r["feeds"][0]["down"] == 20 and r["feeds"][0]["total"] == 20
    assert r["feeds"][0]["hours"] == 12 and r["feeds"][0]["days"] == 0        # the outage line shows months:days:hours
    assert all(u["group"] != "Traffic Detection" for u in r["sensors"]["down"])
    assert [u["id"] for u in r["sensors"]["down"]] == ["1"]          # the VMS fault still shows


def test_a_few_failures_in_a_big_group_are_not_a_feed_outage():
    r = build([S("Traffic Detection", str(i), 1, 1, 1) for i in range(18)]
              + [S("Traffic Detection", "x", 1, 0), S("Traffic Detection", "y", 0, 0)])
    assert r["feeds"] == [] and len(r["sensors"]["down"]) == 2


def test_bluetooth_sensors_come_from_triangulation_with_new_and_recovered():
    def v(verdict, paths=()):
        return {"verdict": verdict, "reason": "r", "paths": [{"id": p, "name": p, "state": "bad"} for p in paths],
                "good": 0, "bad": len(paths), "mixed": 0, "name": "n"}
    now = {"sensors": {"A": v("faulty_high", ["1"]), "B": v("working"), "C": v("faulty_likely", ["2"]), "D": v("no_evidence")}}
    prev = {"sensors": {"A": v("working"), "B": v("faulty_high"), "C": v("faulty_likely")}}
    r = build([S("Bluetooth Paths", "1", 0, 0), S("Bluetooth Paths", "2", 1, 0)], bt_now=now, bt_prev=prev)
    down = {u["id"]: u for u in r["sensors"]["down"] if u["group"] == "Bluetooth"}
    assert set(down) == {"A", "C"}
    assert down["A"]["state"] == "never" and down["C"]["state"] == "down"   # C's path worked once
    assert [u["id"] for u in r["sensors"]["new"]] == ["A"]
    assert [u["id"] for u in r["sensors"]["recovered"]] == ["B"]
    assert r["sensors"]["total"] == 3                                      # no_evidence is not counted


def test_live_context_carries_history_for_the_live_page():
    sensors = [S("Bluetooth Paths", "1", 1, 1, 1), S("Bluetooth Paths", "2", 0, 0, 0), S("VMS", "5", 1, 0)]
    r = build(sensors)
    ctx = attention.live_context(r, "16/11/26 06:02")
    assert ctx["built"] == "16/11/26 06:02"
    assert ctx["paths"]["1"]["st"] == "up" and ctx["paths"]["2"]["nv"] is True
    assert ctx["paths"]["1"]["r"] == "111" and ctx["paths"]["1"]["fl"] is False
    assert [v["id"] for v in ctx["vms"]] == ["5"] and ctx["vms"][0]["new"] is True


def test_live_context_lists_every_bluetooth_sensor_and_places_vms():
    r = build([S("Bluetooth Paths", "1", 1, 1, 1), S("VMS", "5", 1, 1, 1)])
    bt_now = {"sensors": {"A": {"verdict": "working", "reason": "ok", "name": "Alpha", "paths": [{"id": 1, "name": "x"}], "lat": 35.1, "lon": 33.2},
                          "B": {"verdict": "no_evidence", "reason": "", "name": "Beta", "paths": [], "lat": 35.2, "lon": 33.3}}}
    ctx = attention.live_context(r, "x", bt_now, {"VMS": {"5": {"lat": 35.0, "lon": 33.4}}})
    assert ctx["bt"]["A"]["p"] == ["1"] and ctx["bt"]["B"]["v"] == "no_evidence" and ctx["bt"]["B"]["lat"] == 35.2
    assert (ctx["vms"][0]["lat"], ctx["vms"][0]["lon"]) == (35.0, 33.4)


def test_live_context_carries_the_build_time_as_a_safe_utc_string():
    r = build([S("Bluetooth Paths", "1", 1, 1, 1)])
    ctx = lambda iso: attention.live_context(r, "17/11/26 06:02", built_iso=iso)
    assert ctx("2026-11-17T04:02:16.410380+00:00")["built_iso"] == "2026-11-17T04:02:16Z"        # whole seconds, every browser parses it
    assert ctx("2026-11-17T06:02:16+02:00")["built_iso"] == "2026-11-17T04:02:16Z"               # converted to UTC
    assert ctx("2026-11-17T04:02:16")["built_iso"] == "2026-11-17T04:02:16Z"                      # no offset: taken as UTC
    assert ctx("not a time")["built_iso"] is None and ctx(None)["built_iso"] is None
    assert attention.live_context(r, "x")["built"] == "x"                                          # the old call still works


def _node_run(js_body, tmp_path):
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        return None
    f = tmp_path / "t.js"
    f.write_text(js_body, encoding="utf-8")
    r = subprocess.run([node, str(f)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _local_ctx():
    r = build([S("Bluetooth Paths", "1", 1, 1, 1), S("Bluetooth Paths", "2", 1, 1, 1), S("Bluetooth Paths", "3", 1, 1, 1)])
    bt_now = {"sensors": {"A": {"verdict": "working", "reason": "ok", "name": "Alpha", "paths": [{"id": 1, "name": "x"}], "lat": 35.1, "lon": 33.2},
                          "B": {"verdict": "working", "reason": "ok", "name": "Beta", "paths": [{"id": 1, "name": "x"}], "lat": 35.2, "lon": 33.3}},
              "paths": {"1": {"a": "A", "b": "B"}, "2": {"a": "A", "b": None}, "3": {"a": "B", "b": "A"}}}
    ctx = attention.live_context(r, "17/11/26 06:02", bt_now, None, "2026-11-17T04:02:16Z")
    sensors = {"A": {"name": "Alpha", "site_code": "1001"}, "B": {"name": "Beta", "site_code": "1002"}}
    projects = {"Bluetooth": {"A": {"project": "Contract A"}, "B": {"project": "Contract B"}}}
    return ctx, projects, bt_now, sensors


def test_local_copy_adds_projects_to_bluetooth_sensors_and_to_the_ends_of_each_path():
    ctx, projects, bt_now, sensors = _local_ctx()
    assert "show_projects" not in ctx and "proj" not in ctx["bt"]["A"]                         # the published page never has them
    attention.add_projects(ctx, projects, {"Contract A": "supported", "Contract B": "out_of_support"}, bt_now, sensors, note="check this")
    assert ctx["show_projects"] is True and ctx["projects_note"] == "check this"
    assert (ctx["bt"]["A"]["proj"], ctx["bt"]["A"]["acct"]) == ("Contract A", "supported")
    assert (ctx["bt"]["B"]["proj"], ctx["bt"]["B"]["acct"]) == ("Contract B", "out_of_support")
    ends = ctx["paths"]["1"]["projs"]
    assert [(e["c"], e["n"], e["proj"], e["acct"]) for e in ends] == [("1001", "Alpha", "Contract A", "supported"), ("1002", "Beta", "Contract B", "out_of_support")]
    assert [e["c"] for e in ctx["paths"]["2"]["projs"]] == ["1001"]                              # a path with one resolved end lists that end only
    assert [e["c"] for e in ctx["paths"]["3"]["projs"]] == ["1002", "1001"]
    ctx2, _p, bt2, s2 = _local_ctx()
    attention.add_projects(ctx2, {}, {}, bt2, s2)                                                 # no stored projects: "no contract", never a crash
    assert ctx2["bt"]["A"]["proj"] is None and "projects_note" not in ctx2


def test_the_page_names_the_contract_in_every_case_and_only_on_the_local_copy(tmp_path):
    import re
    ctx, projects, bt_now, sensors = _local_ctx()
    attention.add_projects(ctx, projects, {"Contract A": "supported", "Contract B": "out_of_support"}, bt_now, sensors)
    page = live_ui.render(ctx)
    assert '"show_projects": true' in page and '"show_projects"' not in live_ui.render(_local_ctx()[0])
    fn = re.search(r"function projOf\(u\)\{.*?\n\}\n", page, re.S).group(0)
    out = _node_run("var C = {show_projects: true};\n" + fn + "\n" +
                    "var one = {kind:'bt', c:{proj:'Contract A', acct:'supported'}};\n"
                    "console.log(JSON.stringify([projOf(one), projOf({kind:'vms', c:{proj:'X', acct:'out_of_support'}}), projOf({kind:'bt', c:{proj:null}}),\n"
                    "  projOf({kind:'path', c:{projs:[{c:'1001', proj:'Contract A', acct:'supported'}, {c:'1002', proj:'Contract A', acct:'supported'}]}}),\n"
                    "  projOf({kind:'path', c:{projs:[{c:'1001', proj:'Contract A', acct:'supported'}, {c:'1002', proj:'Contract B', acct:'out_of_support'}]}}),\n"
                    "  projOf({kind:'path', c:{projs:[]}}), (C.show_projects = false, projOf(one))]));", tmp_path)
    if out is not None:
        import json
        assert json.loads(out) == ["Contract A", "X (contract ended)", "no contract on record", "Contract A (both ends)",
                                   "1001: Contract A / 1002: Contract B (contract ended)", None, None]


def test_live_page_script_parses_and_its_clock_shows_the_date_only_when_it_is_not_today(tmp_path):
    import json
    import re
    ctx = attention.live_context(build([S("Bluetooth Paths", "1", 1, 1, 1)]), "17/11/26 06:02", built_iso="2026-11-17T04:02:16Z")
    page = live_ui.render(ctx)
    assert '"built_iso": "2026-11-17T04:02:16Z"' in page and "drawFoot()" in page
    main = next(s for s in re.findall(r"<script>(.*?)</script>", page, re.S) if "function poll" in s)
    import shutil
    import subprocess
    if shutil.which("node"):                                                                        # the whole page script must at least parse
        (tmp_path / "live.js").write_text(main, encoding="utf-8")
        chk = subprocess.run([shutil.which("node"), "--check", str(tmp_path / "live.js")], capture_output=True, text=True)
        assert chk.returncode == 0, chk.stderr
    funcs = "\n".join(re.findall(r"^function (?:nicDay|clock|ago)\(.*$", page, re.M))
    assert funcs.count("function") == 3
    # now = 17 Nov 2026, 10:30 in Cyprus (UTC+2)
    out = _node_run("var NOW = Date.parse('2026-11-17T08:30:00Z'); Date.now = function(){ return NOW; };\n" + funcs + "\n" +
                    "var t = function(s){ return Date.parse(s); };\n"
                    "console.log(JSON.stringify([clock(t('2026-11-17T07:10:00Z')), clock(t('2026-11-16T20:05:00Z')), clock(t('2026-11-16T22:30:00Z')),\n"
                    "  clock(null), clock('garbage'), ago(NOW - 20000), ago(NOW - 25 * 60000), ago(NOW - 3 * 3600000), ago(NOW - 47 * 3600000), ago(NOW - 72 * 3600000)]));", tmp_path)
    if out is not None:
        assert json.loads(out) == ["09:10",              # today, Cyprus time (08:30 UTC = 10:30 there)
                                   "16/11 22:05",        # yesterday: the date comes first
                                   "00:30",              # 22:30 UTC is already after midnight in Cyprus: still today
                                   "-", "-", "just now", "25 min ago", "3 h ago", "47 h ago", "3 days ago"]


def test_live_page_data_cannot_break_out_of_the_script_tag():
    r = build([S("Bluetooth Paths", "1", 1, 0), S("VMS", "5", 1, 0)])
    ctx = attention.live_context(r, "16/11/26 06:02")
    ctx["paths"]["1"]["n"] = "</script><img src=x onerror=alert(1)>"
    page = live_ui.render(ctx)
    assert "</script><img" not in page
    assert page.count("</script>") == page.count("<script")                # no script tag opened or closed by the data
    assert live_ui.LIVE_FEED_URL in page and "innerHTML" not in page       # data only ever set as text
