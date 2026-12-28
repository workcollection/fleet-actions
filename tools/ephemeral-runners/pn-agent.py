#!/usr/bin/env python3
"""pn-agent: the docker-host side of the ephemeral runner pair.

It runs on the host that runs the job containers. It holds NO GitHub
credential. The minter (pn-minter.py) sends it one registration token per
start request on stdin.

Commands:
  start   Read KEY=VALUE lines on stdin (REPO, NAME, RUNNER_TOKEN). Check the
          caps, then start one ephemeral runner container. Exit codes:
          0 started, 10 concurrency cap, 11 load too high, 12 disk too low,
          13 GitHub refuses the runner version of IMAGE, 2 bad input,
          1 docker failure.
  status  Print a JSON list of the managed containers.
  reap    Enforce the job timeout, the disk budget and the idle limit. Run it
          from a timer.

The registration token never goes on argv or into the container config. It is
written to a 0600 file, bind-mounted read-only, read by a small wrapper
entrypoint, and deleted as soon as the runner has registered (or after
TOKEN_FILE_MAX_S).
"""
import datetime
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import subprocess
import sys
import time

CONF_FILE = os.environ.get("PN_AGENT_CONF", "/etc/pn-runner/agent.conf")
DEFAULTS = {
    "IMAGE": "myoung34/github-runner:ubuntu-noble",
    "LABELS": "self-hosted,linux,polo-nyan",
    "OWNER": "polo-nyan",
    "MAX_JOBS": "3",
    "CPUS": "2",
    "MEMORY": "3g",
    "PIDS": "2048",
    "DISK_MAX_GB": "12",
    "DISK_FREE_MIN_GB": "30",
    "JOB_TIMEOUT_MIN": "60",
    "IDLE_MAX_MIN": "15",
    "LOAD_MAX": "8",
    # Start gate: "load" = load1 <= LOAD_MAX (the 2026-09-30 guardrail); "psi" = the shared n4 rule
    # (tools/n4-ci-gate/gate_policy.py: package temp < 85 C AND CPU PSI some avg60 < 40 %, or this pool idle and PSI < 70 %).
    # Operator OK 2026-10-27 ('N4 gate ok'). Rollback: GATE_POLICY=load.
    "GATE_POLICY": "load",
    "GATE_POLICY_DIR": "/usr/local/lib/n4-ci-gate",
    "TOKEN_DIR": "/run/pn-runner",
    "TOKEN_FILE_MAX_S": "120",
    # Extra `docker run` arguments, shell-quoted, e.g. a signing identity:
    # --env-file /etc/catboy/runner.env -v /etc/catboy/runner:/run/catboy:ro
    "EXTRA_RUN_ARGS": "",
    # 1 = register with only LABELS (no self-hosted/Linux/X64 defaults), so a job
    # that asks for e.g. [self-hosted, linux] can never land on this runner.
    "NO_DEFAULT_LABELS": "",
    # Runner router phase 0 (repo.catboy.systems docs/plans/runner-router.md; operator OK q-3417): `status` also
    # reports a `capacity` block. Report only: nothing here changes what `start` does.
    "HOST_NAME": "",           # name in the router's host registry; empty = the hostname
    "DRAIN": "",               # 1 = advertise 0 free slots (running jobs finish)
    "MEM_RESERVE_GB": "2",     # kept free for the host itself when counting memory slots
    "BACKUP_WINDOW": "",       # "HH:MM-HH:MM[,HH:MM-HH:MM…]" (vzdump, host backup); inside one: 0 free slots
    # Start nothing for this many hours after GitHub refused the runner version in IMAGE (then one new try). 0 = off.
    # A new IMAGE digest clears the stop at once.
    "REFUSED_HOURS": "24",
    "BACKUP_WINDOW_TZ": "",    # IANA zone the windows are in (e.g. UTC); empty = this host's local time
}
PREFIX = "pn-"
LABEL = "pn.managed"
NAME_RE = re.compile(r"^pn-[a-z0-9-]{3,58}$")

# Wrapper entrypoint: read the token from the mounted file, then hand over to
# the image's own entrypoint. The file itself is deleted on the host side.
WRAPPER = (
    'RUNNER_TOKEN="$(cat /run/pn-token/token)"; export RUNNER_TOKEN; '
    'exec /entrypoint.sh ./bin/Runner.Listener run --startuptype service'
)


def conf():
    c = dict(DEFAULTS)
    if os.path.exists(CONF_FILE):
        for line in open(CONF_FILE):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                c[k.strip()] = v.strip()
    return c


def log(msg):
    print(f"pn-agent: {msg}", flush=True)


def docker(*args, check=True, capture=True):
    r = subprocess.run(["docker", *args], capture_output=capture, text=True)
    if check and r.returncode != 0:
        raise RuntimeError(f"docker {args[0]} failed: {r.stderr.strip()[:300]}")
    return r


def managed():
    """Return the managed containers, running or not.

    `docker ps --size` fails when a container's files change while docker
    measures them (seen: apt replacing a file mid-job). Sizes are then left
    at 0 for this pass instead of failing the whole listing.
    Even the plain listing can fail for a moment while a --rm container is
    being removed ("rw layer snapshot not found"), so retry it.
    """
    args = ["ps", "-a", "--filter", f"label={LABEL}=1", "--format", "{{json .}}"]
    r = docker(*args[:2], "--size", *args[2:], check=False)
    for attempt in range(3):
        if r.returncode == 0:
            break
        time.sleep(1)
        r = docker(*args, check=False)
    if r.returncode != 0:
        raise RuntimeError(f"docker ps failed 3 times: {r.stderr.strip()[:300]}")
    out = r.stdout
    rows = []
    for line in out.splitlines():
        d = json.loads(line)
        labels = dict(kv.split("=", 1) for kv in d.get("Labels", "").split(",") if "=" in kv)
        rows.append({
            "name": d["Names"],
            "state": d["State"],
            "repo": labels.get("pn.repo", ""),
            "started": int(labels.get("pn.started", "0") or 0),
            "size_rw": parse_size(d.get("Size", "0B")),
        })
    return rows


def parse_size(s):
    """'474MB (virtual 1.14GB)' -> bytes of the writable layer."""
    m = re.match(r"\s*([\d.]+)\s*([kKMGT]?B)", s)
    if not m:
        return 0
    mult = {"B": 1, "kB": 1e3, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}[m.group(2)]
    return int(float(m.group(1)) * mult)


def running_job(name):
    """True once the runner has picked up a job."""
    r = docker("logs", "--tail", "400", name, check=False)
    return "Running job:" in (r.stdout + r.stderr)


def registered(name):
    r = docker("logs", "--tail", "200", name, check=False)
    out = r.stdout + r.stderr
    return "Listening for Jobs" in out or "Running job:" in out


# The runner's own error line, matched whole: a job name in the log can never look like it.
REFUSED_RE = re.compile(r"An error occurred: (Runner version v?[\d.]+ is deprecated and cannot receive messages)\.?\s*")


def refused(c):
    """GitHub's refusal of the runner version in IMAGE within REFUSED_HOURS, or "". The containers run with --rm, so
    the text is only in the journal. An unreadable journal is logged and does not stop the pool."""
    hours = float(c["REFUSED_HOURS"])
    if hours <= 0:
        return ""
    try:
        r = subprocess.run(["journalctl", f"IMAGE_NAME={c['IMAGE']}", "PRIORITY=3", "--since", f"-{int(hours * 60)}min",
                            "-o", "cat", "-n", "200", "--no-pager"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"pn-agent: cannot check for a refused runner version: {type(e).__name__}", file=sys.stderr)
        return ""
    if r.returncode != 0 and r.stderr.strip():
        print(f"pn-agent: cannot check for a refused runner version: {r.stderr.strip()[:200]}", file=sys.stderr)
    hits = [m[1] for m in map(REFUSED_RE.fullmatch, r.stdout.splitlines()) if m]
    return hits[-1] if hits else ""


def start_gate(c, running):
    """(allow, why) for one more runner. GATE_POLICY=psi asks the shared n4 rule; if that module cannot be loaded or
    fails, the load rule decides and the log says so (never a silent open gate)."""
    if c.get("GATE_POLICY", "load") == "psi":
        try:
            if c["GATE_POLICY_DIR"] not in sys.path:
                sys.path.insert(0, c["GATE_POLICY_DIR"])
            import gate_policy as G
            gc = G.conf()
            ok, why = G.decide(running, G.read_psi(gc), G.read_temp(gc), gc)
            return ok, f"psi gate: {why}"
        except Exception as e:  # noqa: BLE001
            log(f"gate policy unavailable ({type(e).__name__}: {e}); falling back to the load rule")
    ld = load1()
    return (ld <= float(c["LOAD_MAX"]),
            f"load {ld:.2f} {'<=' if ld <= float(c['LOAD_MAX']) else '>'} {c['LOAD_MAX']}")


def load1():
    return float(open("/proc/loadavg").read().split()[0])


def disk_free_gb(path="/var/lib/docker"):
    p = path if os.path.exists(path) else "/"
    return shutil.disk_usage(p).free / 1e9


# --add-host <dns-name>:<IPv4> (docker also takes IPv6, but the signing pins are IPv4).
ADD_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)+:"
                         r"(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}$")


def extra_run_args(raw):
    """EXTRA_RUN_ARGS, restricted to what a signing identity needs:
    `--env-file <abs path>`, `-v <abs src>:<abs dst>:ro` and `--add-host <name>:<ip>`
    pairs (the last pins e.g. the CA/TSA names when public DNS points elsewhere).
    Anything else (a docker.sock mount, --privileged, a rw mount, --network host...)
    is an error."""
    args = shlex.split(raw)
    if len(args) % 2:
        raise ValueError(f"EXTRA_RUN_ARGS: odd number of words: {args}")
    for flag, val in zip(args[0::2], args[1::2]):
        if flag == "--env-file" and val.startswith("/"):
            continue
        if flag == "--add-host" and ADD_HOST_RE.match(val):
            continue
        parts = val.split(":")
        if flag == "-v" and len(parts) == 3 and parts[2] == "ro" \
                and parts[0].startswith("/") and parts[1].startswith("/") \
                and "docker.sock" not in val:
            continue
        raise ValueError(f"EXTRA_RUN_ARGS: only '--env-file /path' and '-v /src:/dst:ro' are allowed, got '{flag} {val}'")
    return args


def cmd_start(c):
    fields = {}
    for line in sys.stdin.read().splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            fields[k.strip()] = v.strip()
    repo, token = fields.get("REPO", ""), fields.get("RUNNER_TOKEN", "")
    try:
        extra = extra_run_args(c["EXTRA_RUN_ARGS"])
    except ValueError as e:
        log(f"start: refusing, {e}")
        return 2
    owner = c["OWNER"]
    if not re.fullmatch(rf"{re.escape(owner)}/[A-Za-z0-9._-]+", repo) or not token:
        log("start: bad input (REPO or RUNNER_TOKEN missing or invalid)")
        return 2
    why = refused(c)
    if why:
        log(f"start {repo}: GitHub refuses this image: {why}. Set a newer IMAGE in {CONF_FILE}")
        return 13
    live = [r for r in managed() if r["state"] in ("running", "created", "restarting")]
    if len(live) >= int(c["MAX_JOBS"]):
        log(f"start {repo}: cap reached ({len(live)}/{c['MAX_JOBS']})")
        return 10
    allow, why = start_gate(c, len(live))
    if not allow:
        log(f"start {repo}: {why}, skipping")
        return 11
    if disk_free_gb() < float(c["DISK_FREE_MIN_GB"]):
        log(f"start {repo}: disk free {disk_free_gb():.0f} GB < {c['DISK_FREE_MIN_GB']} GB")
        return 12
    slug = re.sub(r"[^a-z0-9-]+", "-", repo.split("/", 1)[1].lower()).strip("-")[:40]
    name = f"{PREFIX}{slug}-{secrets.token_hex(3)}"
    if not NAME_RE.match(name):
        log(f"start: generated name {name!r} is invalid")
        return 2
    tdir = os.path.join(c["TOKEN_DIR"], name)
    os.makedirs(tdir, mode=0o700, exist_ok=True)
    tfile = os.path.join(tdir, "token")
    fd = os.open(tfile, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token)
    now = int(time.time())
    args = [
        "run", "-d", "--rm", "--name", name,
        "--label", f"{LABEL}=1", "--label", f"pn.repo={repo}", "--label", f"pn.started={now}",
        "--cpus", c["CPUS"], "--memory", c["MEMORY"], "--memory-swap", c["MEMORY"],
        "--pids-limit", c["PIDS"],
        "--log-driver", "journald", "--log-opt", f"tag=pn-runner/{name}",
        "-v", f"{tdir}:/run/pn-token:ro",
        "-e", f"REPO_URL=https://github.com/{repo}", "-e", "RUNNER_SCOPE=repo",
        "-e", f"RUNNER_NAME={name}", "-e", f"LABELS={c['LABELS']}",
        "-e", "EPHEMERAL=1", "-e", "DISABLE_AUTO_UPDATE=1", "-e", "UNSET_CONFIG_VARS=true",
        "-e", "RUNNER_WORKDIR=/tmp/runner/work",
        *(["-e", "NO_DEFAULT_LABELS=1"] if c["NO_DEFAULT_LABELS"] == "1" else []),
        *extra,
        "--entrypoint", "/bin/bash", c["IMAGE"], "-c", WRAPPER,
    ]
    r = docker(*args, check=False)
    if r.returncode != 0:
        shutil.rmtree(tdir, ignore_errors=True)
        log(f"start {repo}: docker run failed: {r.stderr.strip()[:300]}")
        return 1
    log(f"started {name} for {repo}")
    print(json.dumps({"name": name, "repo": repo}))
    return 0


def remove_token_dir(c, name):
    shutil.rmtree(os.path.join(c["TOKEN_DIR"], name), ignore_errors=True)


def cmd_reap(c):
    now = time.time()
    timeout = int(c["JOB_TIMEOUT_MIN"]) * 60
    idle_max = int(c["IDLE_MAX_MIN"]) * 60
    disk_max = float(c["DISK_MAX_GB"]) * 1e9
    token_max = int(c["TOKEN_FILE_MAX_S"])
    rows = managed()
    names = {r["name"] for r in rows}
    for r in rows:
        name, age = r["name"], now - r["started"]
        if r["state"] != "running":
            if r["state"] in ("exited", "dead", "created") and age > 300:
                docker("rm", "-f", name, check=False)
                remove_token_dir(c, name)
            continue
        # The token file is only needed until the runner has registered.
        tdir = os.path.join(c["TOKEN_DIR"], name)
        if os.path.isdir(tdir) and (registered(name) or age > token_max):
            remove_token_dir(c, name)
        if age > timeout:
            log(f"reap {name} ({r['repo']}): job timeout {age / 60:.0f} min > {timeout // 60} min")
            docker("stop", "-t", "30", name, check=False)
        elif r["size_rw"] > disk_max:
            log(f"reap {name} ({r['repo']}): writable layer {r['size_rw'] / 1e9:.1f} GB > {disk_max / 1e9:.0f} GB")
            docker("kill", name, check=False)
        elif age > idle_max and not running_job(name):
            log(f"reap {name} ({r['repo']}): idle {age / 60:.0f} min with no job")
            docker("stop", "-t", "30", name, check=False)
    # Token dirs whose container is gone (docker run failed, or --rm removed it).
    if os.path.isdir(c["TOKEN_DIR"]):
        for d in os.listdir(c["TOKEN_DIR"]):
            if d not in names:
                remove_token_dir(c, d)
    return 0


def docker_mem_gb(s):
    """docker --memory value ('3g', '512m', '3072M', bytes) -> GiB."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([bkmg]?)\s*", s.lower())
    if not m:
        raise ValueError(f"MEMORY {s!r} is not a docker memory size")
    return float(m.group(1)) * {"": 1, "b": 1, "k": 2**10, "m": 2**20, "g": 2**30}[m.group(2)] / 2**30


def mem_available_gb():
    for line in open("/proc/meminfo"):
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) / 1024 / 1024
    raise ValueError("MemAvailable missing from /proc/meminfo")


def in_window(spec, now=None, tz=""):
    """True if the time is inside any "HH:MM-HH:MM" window of the comma list (a window may wrap midnight).
    tz: an IANA zone the windows are written in (e.g. UTC); empty = local time. Empty spec = never.
    A malformed window or unknown zone raises, so the capacity block fails closed (0 slots)."""
    if not spec.strip():
        return False
    now = time.time() if now is None else now
    if tz.strip():
        from zoneinfo import ZoneInfo
        t = datetime.datetime.fromtimestamp(now, ZoneInfo(tz.strip()))
        cur = t.hour * 60 + t.minute
    else:
        t = time.localtime(now)
        cur = t.tm_hour * 60 + t.tm_min
    for w in spec.split(","):
        if not w.strip():
            continue
        a, b = (int(h) * 60 + int(m) for h, m in (x.strip().split(":") for x in w.split("-")))
        if a <= cur < b if a <= b else (cur >= a or cur < b):
            return True
    return False


def capacity(c, live, allow, why):
    """What this host could take now, for the runner router. Slots are the smallest of the free job slots and the
    memory slots, and 0 when draining, inside the backup window, short of disk, or when the start gate is shut."""
    job_mem = docker_mem_gb(c["MEMORY"])
    mem = mem_available_gb()
    mem_slots = max(0, int((mem - float(c["MEM_RESERVE_GB"])) // job_mem)) if job_mem > 0 else 0
    free_jobs = max(0, int(c["MAX_JOBS"]) - live)
    stops = []
    if c.get("DRAIN", "").strip() in ("1", "true", "yes"):
        stops.append("drain")
    if in_window(c.get("BACKUP_WINDOW", ""), tz=c.get("BACKUP_WINDOW_TZ", "")):
        stops.append(f"backup window {c['BACKUP_WINDOW']} {c.get('BACKUP_WINDOW_TZ') or 'local'}")
    if disk_free_gb() < float(c["DISK_FREE_MIN_GB"]):
        stops.append(f"disk free < {c['DISK_FREE_MIN_GB']} GB")
    if not allow:
        stops.append(why)
    labels = [x.strip() for x in c["LABELS"].split(",") if x.strip()]
    return {"host": c.get("HOST_NAME") or socket.gethostname(), "labels": labels, "ncpu": os.cpu_count(),
            "mem_avail_gb": round(mem, 1), "job_mem_gb": round(job_mem, 2), "mem_slots": mem_slots,
            "free_jobs": free_jobs, "slots_free": 0 if stops else min(free_jobs, mem_slots),
            "admit": 0 if stops or not min(free_jobs, mem_slots) else 1, "stops": stops}


def cmd_status(c):
    now = time.time()
    rows = managed()
    for r in rows:
        r["age_min"] = round((now - r["started"]) / 60, 1)
        r["job"] = r["state"] == "running" and running_job(r["name"])
    live = [r for r in rows if r.get("state") in ("running", "created", "restarting")]
    allow, why = start_gate(c, len(live))
    try:
        cap = capacity(c, len(live), allow, why)
    except Exception as e:  # noqa: BLE001  the capacity report must never break `status` for pn-minter
        cap = {"error": f"{type(e).__name__}: {e}", "slots_free": 0}
    refused_why = refused(c)
    if refused_why:
        cap = dict(cap, slots_free=0, admit=0, stops=cap.get("stops", []) + [f"refused by GitHub: {refused_why}"])
    print(json.dumps({"load1": load1(), "disk_free_gb": round(disk_free_gb(), 1),
                      "max_jobs": int(c["MAX_JOBS"]), "containers": rows,
                      "gate": {"policy": c.get("GATE_POLICY", "load"), "allow": allow, "why": why},
                      "capacity": cap, "refused": refused_why}))
    return 0


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in ("start", "status", "reap"):
        print(__doc__, file=sys.stderr)
        return 2
    c = conf()
    os.makedirs(c["TOKEN_DIR"], mode=0o700, exist_ok=True)
    return {"start": cmd_start, "status": cmd_status, "reap": cmd_reap}[sys.argv[1]](c)


if __name__ == "__main__":
    sys.exit(main())
