#!/usr/bin/env python3
"""pn-minter keeps its ETag cache small: an entry that no tick has used for ETAG_KEEP_S is dropped,
an entry that is still used stays, and an old state file without the "used" field is not emptied at once.
Run: python3 tools/ephemeral-runners/test_minter_etags.py   (no network)"""
import importlib.util, os, time
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("minter", os.path.join(here, "pn-minter.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
fails = []


def check(name, ok, detail=""):
    print(("ok  " if ok else "FAIL"), name, "" if ok else detail)
    fails.append(name) if not ok else None


now = time.time()
state = {"etags": {
    "/old": {"etag": "a", "data": [], "used": now - m.ETAG_KEEP_S - 60},
    "/fresh": {"etag": "b", "data": [], "used": now - 60},
    "/legacy": {"etag": "c", "data": []},
}}
gh = m.GitHub("t", state)
check("an entry unused for longer than ETAG_KEEP_S is dropped", "/old" not in state["etags"])
check("an entry used a minute ago stays", "/fresh" in state["etags"])
check("an entry of an old state file stays and gets a time", abs(state["etags"]["/legacy"].get("used", 0) - now) < 30)
check("the client works on the state's own map", gh.etags is state["etags"])
check("ETAG_KEEP_S is longer than the repo list cache", m.ETAG_KEEP_S > int(m.DEFAULTS["REPO_CACHE_S"]))
check("no state at all gives an empty map", m.GitHub("t", {}).etags == {})
raise SystemExit(1 if fails else 0)
