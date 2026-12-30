#!/usr/bin/env python3
"""GitHub refuses an outdated runner version: the agent sees it in the journal and starts nothing, the minter mints no
token and alerts once a day, and both go on by themselves when IMAGE changes. No network, no docker.
Run: python3 tools/ephemeral-runners/test_runner_refused.py   (CI runs it)"""
import contextlib, importlib.util, io, json, os, shutil, subprocess, sys, tempfile, time
here = os.path.dirname(os.path.abspath(__file__))


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), os.path.join(here, name + ".py"))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    return mod


A, M = load("pn-agent"), load("pn-minter")
tmp = tempfile.mkdtemp()
fails = []


def check(name, ok, detail=""):
    print(("ok  " if ok else "FAIL"), name, "" if ok else detail)
    fails.append(name) if not ok else None


# --- agent ------------------------------------------------------------------------------------------
LINE = "An error occurred: Runner version v2.337.0 is deprecated and cannot receive messages."
WHY = "Runner version v2.337.0 is deprecated and cannot receive messages"
c = dict(A.DEFAULTS, IMAGE="img@sha256:old", TOKEN_DIR=tmp)
seen, real_run = [], subprocess.run


def journal(out="", rc=0, err="", exc=None):
    def run(args, **k):
        seen.append(args)
        if exc:
            raise exc
        return subprocess.CompletedProcess(args, rc, out, err)
    A.subprocess.run = run


def refused(conf=c):
    err = io.StringIO()
    out = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
        why = A.refused(conf)
    return why, out.getvalue(), err.getvalue()


journal(f"other error\n{LINE}\n")
check("the refusal is found", refused()[0] == WHY, refused())
check("only this image, only errors, only the last 24 h", {"IMAGE_NAME=img@sha256:old", "PRIORITY=3", "-1440min"} <= set(seen[-1]), seen[-1])
for text in ("", "Running job: " + LINE, LINE + " (job name)", "Runner version v2.337.0 is deprecated and cannot receive messages"):
    journal(text + "\n")
    check(f"not a refusal: {text[:40]!r}", refused()[0] == "", refused())
seen.clear()
check("REFUSED_HOURS=0 switches it off", refused(dict(c, REFUSED_HOURS="0"))[0] == "" and not seen)
journal(exc=OSError("no journalctl"))
why, out, err = refused()
check("no journal: go on, say so on stderr, keep stdout clean for status", why == "" and out == "" and "cannot check" in err, (why, out, err))
journal(rc=1, err="Failed to open journal")
check("a journal error is said too", refused()[0] == "" and "Failed to open" in refused()[2])
journal(rc=1)
check("rc 1 without text (no entries) is quiet", refused() == ("", "", ""), refused())

A.managed = lambda: []
A.load1, A.disk_free_gb, A.mem_available_gb = (lambda: 1.0), (lambda path="": 100.0), (lambda: 20.0)
ran = []
A.docker = lambda *a, **k: ran.append(a) or subprocess.CompletedProcess(a, 0, "", "")


def start():
    A.sys.stdin = io.StringIO("REPO=polo-nyan/x\nRUNNER_TOKEN=t\n")
    with contextlib.redirect_stdout(io.StringIO()):
        return A.cmd_start(c)


journal(LINE + "\n")
check("start exits 13 and runs no container", start() == 13 and not ran, ran)
out = io.StringIO()
with contextlib.redirect_stdout(out):
    A.cmd_status(c)
st = json.loads(out.getvalue())
check("status reports it, 0 slots", st["refused"] == WHY and st["capacity"]["slots_free"] == 0
      and "refused by GitHub" in st["capacity"]["stops"][-1], st)
journal("")
check("a new image starts again", start() == 0 and len(ran) == 1, ran)
A.subprocess.run, A.sys.stdin = real_run, sys.__stdin__

# --- minter -----------------------------------------------------------------------------------------
posts, mails = [], []


class GH:
    def __init__(self, token, state):
        self.api = state.setdefault("api", {"calls": [], "remaining": None, "reset": 0})

    def call(self, method, path, cache=False):
        posts.append((method, path))
        if path.startswith("/user/repos"):
            return [{"owner": {"login": "polo-nyan"}, "full_name": "polo-nyan/x", "private": True, "archived": False}]
        if "status=queued" in path:
            return {"workflow_runs": [{"id": 1, "path": ".github/workflows/ci.yml", "event": "push", "actor": {"login": "polo-nyan"},
                                       "head_repository": {"full_name": "polo-nyan/x"}}]}
        if "status=in_progress" in path:
            return {"workflow_runs": []}
        if "/jobs?" in path:            # queued for 2 h: would page as a stall
            return {"jobs": [{"id": 7, "name": "t", "status": "queued", "labels": ["self-hosted", "linux"],
                              "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 7200))}]}
        return {"token": "REG"} if path.endswith("registration-token") else {"runners": []}


state_refused, started = [WHY], []


def agent(c, sub, stdin=None, cmd=None):
    if sub == "start":
        started.append(stdin)
        return subprocess.CompletedProcess([], 0, "started pn-1\n", "")
    d = {"load1": 1.0, "disk_free_gb": 100, "max_jobs": 3, "containers": [], "gate": {"allow": True},
         "capacity": {"slots_free": 3}}
    if state_refused[0] is not None:
        d["refused"] = state_refused[0]
    return subprocess.CompletedProcess([], 0, json.dumps(d), "")


def tick():
    posts.clear(); mails.clear(); started.clear()
    with contextlib.redirect_stdout(io.StringIO()):
        rc = M.main()
    return rc, [m for m in mails], any(p.endswith("registration-token") for _, p in posts)


M.GitHub, M.agent = GH, agent
M.CONF_FILE = os.path.join(tmp, "minter.conf")
with open(M.CONF_FILE, "w") as f:
    f.write(f"AGENT_CMD=x\nNOTIFY_CMD=mail\nSTATE={tmp}/state.json\n")
os.environ["GH_TOKEN"], sys.argv = "x", ["pn-minter"]
M.subprocess.run = lambda args, **k: mails.append(args[-1])
rc, mail, token = tick()
check("refused: no token, no start, one alert, no second alert for the waiting queue",
      rc == 0 and not token and not started and len(mail) == 1 and WHY in mail[0], (rc, mail, token))
check("the next tick is quiet", tick() == (0, [], False))
with open(f"{tmp}/state.json") as f:
    s = json.load(f)
s["alerts"]["refused"] -= 2 * 3600
with open(f"{tmp}/state.json", "w") as f:
    json.dump(s, f)
check("still quiet after 2 h (once a day, not hourly)", tick()[1] == [])
state_refused[0] = ""
rc, mail, token = tick()
check("cleared: token minted, runner started", token and len(started) == 1, (rc, mail, token))
state_refused[0] = WHY
check("refused again: a new alert at once", len(tick()[1]) == 1)
state_refused[0] = None
check("an older agent without the field works as before", tick()[2] and len(started) == 1)
M.subprocess.run = real_run
shutil.rmtree(tmp, ignore_errors=True)
print("FAILED: " + ", ".join(fails) if fails else "all ok")
sys.exit(1 if fails else 0)
