#!/usr/bin/env python3
"""pn-minter keeps only the fields it reads from the cached runs and jobs lists (t-f74b11, state size):
queued_jobs() gives the same answer from slim lists as from full ones, old cache entries shrink on load,
fresh and 304 answers have one shape, and every field queued_jobs() reads is kept (no network).
Run: python3 tools/ephemeral-runners/test_minter_slim.py   (CI runs it)"""
import importlib.util, inspect, io, json, os, re, sys, urllib.error
here = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("minter", os.path.join(here, "pn-minter.py"))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
fails = []


def check(name, ok, detail=""):
    print(("ok  " if ok else "FAIL"), name, "" if ok else detail)
    fails.append(name) if not ok else None


BULK = {"url": "https://api.github.com/x" * 4, "html_url": "https://github.com/x" * 4, "node_id": "WFR_" + "a" * 20,
        "head_commit": {"id": "f" * 40, "message": "m" * 400, "author": {"name": "n", "email": "e"}},
        "repository": {"full_name": "polo-nyan/a", "description": "d" * 200, "owner": {"login": "polo-nyan"}},
        "pull_requests": [], "display_title": "t" * 80}


def run(i, path, event="push", head="polo-nyan/a", actor="polo-nyan"):
    return dict(BULK, id=i, path=path, event=event, name="CI", status="queued", head_sha="f" * 40,
                head_repository={"full_name": head, "owner": {"login": head.split("/")[0]}, "description": "x" * 200},
                actor={"login": actor, "id": 1, "avatar_url": "https://a/" + "z" * 60})


def job(i, labels, status="queued", name="build"):
    return {"id": i, "run_id": 1, "status": status, "labels": labels, "name": name, "created_at": "2026-12-23T01:00:00Z",
            "steps": [{"name": "s", "status": "queued"}] * 10, "runner_name": None, "html_url": "https://g/" + "j" * 60,
            "check_run_url": "https://api/" + "c" * 60, "head_sha": "f" * 40, "workflow_name": "CI"}


RUNS = {"workflow_runs": [run(11, ".github/workflows/ci.yml"),
                          run(12, ".github/workflows/pr.yml", event="pull_request", head="fork/a"),
                          run(13, ".github/workflows/docker.yml"),
                          run(14, ".github/workflows/rel.yml", event="workflow_dispatch", actor="someone")]}
JOBS = {11: {"jobs": [job(1, ["self-hosted", "linux"]), job(2, ["ubuntu-latest"]), job(3, ["self-hosted", "gpu"]),
                      job(4, ["self-hosted", "linux"], status="in_progress")]},
        12: {"jobs": [job(5, ["self-hosted", "linux"])]},
        13: {"jobs": [job(6, ["self-hosted", "linux"], name="image")]},
        14: {"jobs": [job(7, ["self-hosted", "linux", "signing"])]}}


class FakeGH:
    """Answers queued_jobs()' two calls with the full lists, or with what the cache now keeps."""
    def __init__(self, slim):
        self.slim = slim

    def call(self, method, path, cache=False):
        if "/jobs" in path:
            data = JOBS[int(path.split("/runs/")[1].split("/")[0])]
        elif "status=queued" in path:
            data = RUNS
        else:
            data = {"workflow_runs": []}
        data = json.loads(json.dumps(data))
        f = m.slim_for(path) if self.slim else None
        return f(data) if f else data


# --- 1. same answer from slim and full lists ---------------------------------------------------------
def conf(**kw):
    c = dict(m.DEFAULTS, OWNER="polo-nyan", JOB_LABELS_OK="self-hosted,linux,signing", ALLOW_PUBLIC="",
             EXCLUDE_WORKFLOWS="polo-nyan/a:.github/workflows/docker.yml"); c.update(kw)
    return c


for label, c, public in (("default pool", conf(), False), ("public repo rules", conf(PUBLIC_EVENTS="push"), True),
                         ("signing pool (REQUIRE_LABELS)", conf(REQUIRE_LABELS="signing"), False),
                         ("excluded by job name", conf(EXCLUDE_WORKFLOWS="polo-nyan/a:.github/workflows/ci.yml#build"), False)):
    full = m.queued_jobs(c, FakeGH(False), "polo-nyan/a", public=public)
    slim = m.queued_jobs(c, FakeGH(True), "polo-nyan/a", public=public)
    check(f"queued_jobs: slim == full ({label}, {len(full)} jobs)", full == slim and len(full) > 0, (full, slim))
reasons = {j["job"]: j["reason"] for j in m.queued_jobs(conf(PUBLIC_EVENTS="push"), FakeGH(True), "polo-nyan/a", public=True)}
check("slim lists still tell fork PR, excluded, labels and public actor apart",
      reasons.get(5) == "pull_request from a fork" and reasons.get(6) == "excluded (needs docker)"
      and (reasons.get(3) or "").startswith("labels") and (reasons.get(7) or "").startswith("public repo"), reasons)

# --- 2. size ----------------------------------------------------------------------------------------
full_b, slim_b = len(json.dumps(RUNS)), len(json.dumps(m.slim_runs(RUNS)))
check(f"runs list shrinks ({full_b} -> {slim_b} bytes)", slim_b * 5 < full_b, (full_b, slim_b))
jf, js = len(json.dumps(JOBS[11])), len(json.dumps(m.slim_jobs(JOBS[11])))
check(f"jobs list shrinks ({jf} -> {js} bytes)", js * 5 < jf, (jf, js))
check("slimming is idempotent", m.slim_runs(m.slim_runs(RUNS)) == m.slim_runs(RUNS)
      and m.slim_jobs(m.slim_jobs(JOBS[11])) == m.slim_jobs(JOBS[11]))
check("empty and missing answers", m.slim_runs(None) == {"workflow_runs": []} and m.slim_jobs({}) == {"jobs": []})
check("slim_for: runs, jobs, others kept whole",
      m.slim_for("/repos/o/r/actions/runs?status=queued&per_page=30") is m.slim_runs
      and m.slim_for("/repos/o/r/actions/runs/5/jobs?filter=latest&per_page=100") is m.slim_jobs
      and m.slim_for("/user/repos?affiliation=owner") is None and m.slim_for("/repos/o/r/actions/runners") is None)

# --- 3. old cache entries shrink on load; other entries stay ------------------------------------------
rp, jp, other = "/repos/o/r/actions/runs?status=queued&per_page=30", "/repos/o/r/actions/runs/11/jobs?filter=latest&per_page=100", "/x"
state = {"etags": {rp: {"etag": "W/1", "data": RUNS}, jp: {"etag": "W/2", "data": JOBS[11]}, other: {"etag": "W/3", "data": {"k": "v" * 50}}}}
before = len(json.dumps(state))
m.GitHub("t", state)
check(f"load: old entries shrink ({before} -> {len(json.dumps(state))} bytes)",
      state["etags"][rp]["data"] == m.slim_runs(RUNS) and state["etags"][jp]["data"] == m.slim_jobs(JOBS[11])
      and state["etags"][rp]["etag"] == "W/1" and state["etags"][other]["data"] == {"k": "v" * 50})

# --- 4. fresh 200 and 304 give the same shape ---------------------------------------------------------
class Resp(io.BytesIO):
    def __init__(self, body, headers):
        super().__init__(body); self.headers = headers
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


answers = []
m.urllib.request.urlopen = lambda req, timeout=30: answers.pop(0)(req)
st = {}
gh = m.GitHub("t", st)
answers.append(lambda req: Resp(json.dumps(RUNS).encode(), {"ETag": "W/9", "X-RateLimit-Remaining": "4000"}))
fresh = gh.call("GET", rp, cache=True)
def not_modified(req):
    check("second call is conditional", req.get_header("If-none-match") == "W/9", req.header_items())
    raise urllib.error.HTTPError(req.full_url, 304, "Not Modified", {"X-RateLimit-Remaining": "4000"}, None)
answers.append(not_modified)
again = gh.call("GET", rp, cache=True)
check("fresh answer is slim, stored slim, 304 returns the same",
      fresh == m.slim_runs(RUNS) and st["etags"][rp]["data"] == fresh and again == fresh)
answers.append(lambda req: Resp(json.dumps({"total_count": 1, "runners": [{"id": 1, "name": "pn-x", "status": "offline", "busy": False}]}).encode(), {}))
check("a call without cache is not slimmed", gh.call("GET", "/repos/o/r/actions/runners?per_page=100")["runners"][0]["name"] == "pn-x")

# --- 5. every field queued_jobs() reads is kept --------------------------------------------------------
src = inspect.getsource(m.queued_jobs)
run_reads = set(re.findall(r"""run\[["'](\w+)["']\]|run\.get\(["'](\w+)["']""", src))
job_reads = set(re.findall(r"""\bj\[["'](\w+)["']\]|\bj\.get\(["'](\w+)["']""", src))
run_reads = {a or b for a, b in run_reads}
job_reads = {a or b for a, b in job_reads}
kept_run = set(m.RUN_FIELDS) | {"head_repository", "actor"}
check(f"run fields read {sorted(run_reads)} are kept", run_reads and run_reads <= kept_run, run_reads - kept_run)
check(f"job fields read {sorted(job_reads)} are kept", job_reads and job_reads <= set(m.JOB_FIELDS), job_reads - set(m.JOB_FIELDS))
nested = set(re.findall(r"""\(run\.get\(["'](\w+)["']\) or \{\}\)\.get\(["'](\w+)["']\)""", src))
check(f"nested run fields {sorted(nested)} are kept", nested and nested <= {("head_repository", "full_name"), ("actor", "login")}, nested)

print("all ok" if not fails else f"{len(fails)} FAILED: {fails}")
sys.exit(1 if fails else 0)
