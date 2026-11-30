"""Lengths of time read the same on the Live and Routes tabs: "3 days, 9 hours and 29 minutes"."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "runner"))
sys.path.insert(0, str(ROOT / "tools"))

import duration_text
import live_ui
import routes_page


def test_both_tabs_carry_the_shared_wording_code_and_no_leftover_marker():
    for page in (live_ui.render({}), routes_page.build_routes_page(None)):
        assert duration_text.DURATION_JS in page
        assert "__DURATION_JS__" not in page


def test_the_old_formats_are_gone():
    live, routes = live_ui.render({}), routes_page.build_routes_page(None)
    assert "(dd:hh:mm)" not in live and "(months:days:hours)" not in live
    assert "min ago')" not in routes and "minutesText(age)" in routes


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_the_wording_in_the_browser_code():
    cases = [("minutesText", 4895, "3 days, 9 hours and 35 minutes"), ("minutesText", 4889, "3 days, 9 hours and 29 minutes"),
             ("minutesText", 1441, "1 day and 1 minute"), ("minutesText", 60, "1 hour"), ("minutesText", 25, "25 minutes"),
             ("minutesText", 0.2, "less than a minute"), ("minutesText", -5, "less than a minute"),
             ("hoursText", 170 * 24 + 23, "5 months, 20 days and 23 hours"), ("hoursText", 170 * 24, "5 months and 20 days"),
             ("hoursText", 720, "1 month"), ("hoursText", 719, "29 days and 23 hours"), ("hoursText", 5, "5 hours"),
             ("hoursText", 0, "less than an hour")]
    script = duration_text.DURATION_JS + "\nvar cases = %s;\nconsole.log(JSON.stringify(cases.map(function(c){ return " \
             "[this[c[0]](c[1])]; }, globalThis)));" % json.dumps(cases)
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert [r[0] for r in json.loads(out.stdout)] == [c[2] for c in cases]
