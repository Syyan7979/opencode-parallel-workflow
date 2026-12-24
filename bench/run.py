#!/usr/bin/env python3
"""Run one benchmark task against one version of the workflow.

    python3 bench/run.py --task small --ref v1.4.3 --model opencode-go/deepseek-v4.1-flash#high --out DIR [--go]

Without --go it only prepares DIR and prints the command: nothing is sent to a model.
With --go it runs OpenCode, which costs money, then runs the hidden tests and records
usage. It stops the run when the estimated cost passes --max-usd. A step is recorded
when it ends, so the steps in flight can take the total slightly past the limit. The workflow is installed into a config inside DIR; your own config is not
touched. Sessions and credentials stay in your normal OpenCode data directory.
OpenCode runs with --auto, so the agents act without asking: use it only on these fixtures.
"""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BENCH = Path(__file__).resolve().parent
PACKAGE = BENCH.parent
TASKS = sorted(p.name for p in (BENCH / "tasks").iterdir())


def run(*command, **options):
    return subprocess.run(command, check=True, capture_output=True, text=True, **options).stdout


def check(task, project):
    """Run the hidden tests on a copy of the project, so the run never sees them."""
    with tempfile.TemporaryDirectory() as temp:
        copy = Path(temp) / "project"
        shutil.copytree(project, copy, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        shutil.copy(BENCH / "tasks" / task / "check" / "test_hidden.py", copy / "test_hidden.py")
        try:
            done = subprocess.run([sys.executable, "-B", "-m", "unittest", "test_hidden"], cwd=copy,
                                  capture_output=True, text=True, timeout=120)
        except subprocess.TimeoutExpired:
            return False, "hidden tests timed out"
        return done.returncode == 0, done.stderr[-2000:]


def prepare(task, ref, out, buffer=None):
    """A fresh project repository and a config with the workflow at ref installed."""
    out.mkdir(parents=True)
    project, package = out / "project", out / "package"
    shutil.copytree(BENCH / "tasks" / task / "repo", project)
    git = ("git", "-C", str(project), "-c", "user.name=Bench", "-c", "user.email=bench@example.invalid")
    run(*git, "init", "-q", "-b", "main")
    run(*git, "config", "user.name", "Bench")
    run(*git, "config", "user.email", "bench@example.invalid")
    run(*git, "add", "-A")
    run(*git, "commit", "-q", "-m", "fixture")
    package.mkdir()
    archive = subprocess.run(["git", "-C", str(PACKAGE), "archive", ref], check=True, capture_output=True).stdout
    subprocess.run(["tar", "-x", "-C", str(package)], input=archive, check=True)
    env = {**os.environ, "XDG_CONFIG_HOME": str(out / "config"), "XDG_DATA_HOME": str(out / "install-data")}
    env.pop("OPENCODE_CONFIG", None)
    env.pop("OPENCODE_CONFIG_CONTENT", None)
    run("bash", str(package / "install.sh"), "--yes", env=env)
    # Routing off, so every agent uses the model under test.
    routing = out / "config" / "opencode-parallel-workflow" / "model-routing.json"
    settings = json.loads(routing.read_text())
    settings["modelRouting"]["enabled"] = False
    routing.write_text(json.dumps(settings, indent=2))
    if buffer is not None:
        config = out / "config" / "opencode" / "opencode.json"
        settings = json.loads(config.read_text())
        settings["compaction"] = {"buffer": buffer}
        config.write_text(json.dumps(settings, indent=2))
    return project


def usage(out, project, started):
    """Usage of this run only: the session families rooted in this project's sessions."""
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(PACKAGE / "files" / "lib"))
    import sqlite3
    import usage_report

    uri = usage_report.default_db().resolve().as_uri() + "?mode=ro"
    db = sqlite3.connect(uri, uri=True)
    try:
        roots = {row[0] for row in db.execute(
            "select id from session_v2 where parent_id is null and directory=?", (str(project),))}
    finally:
        db.close()
    report = usage_report.build_report(usage_report.default_db(), (time.time() - started) / 86400 + 0.001)
    rows = [r for r in report["session_rows"] if r["root"] in roots]
    keys = [k for k, v in rows[0].items() if isinstance(v, (int, float))] if rows else []
    totals = {k: (max if k == "max_context" else sum)(r[k] for r in rows) for k in keys}
    return {"roots": sorted(roots), "totals": totals, "rows": rows}


def stop(process):
    """Stop OpenCode and everything it started; its private server holds the session."""
    for sign in (signal.SIGINT, signal.SIGKILL):
        try:
            os.killpg(process.pid, sign)
        except ProcessLookupError:
            return
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pass


def over_budget(totals, max_usd):
    """Why the run must stop, or None. An unpriced step cannot be held to a limit."""
    if totals.get("unpriced_steps"):
        return "stopped: a step has no catalog price"
    if totals.get("estimated_cost", 0) >= max_usd:
        return "stopped: cost limit"
    return None


def watch(command, project, env, log, minutes, max_usd, measure, poll=10):
    """Run the command until it ends, its time is up or its cost passes the limit."""
    deadline = time.time() + minutes * 60
    process = subprocess.Popen(command, cwd=project, env=env, stdin=subprocess.DEVNULL,
                               stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        while True:
            try:
                code = process.wait(timeout=poll)
                return "finished" if code == 0 else f"exit {code}"
            except subprocess.TimeoutExpired:
                pass
            reason = "timed out" if time.time() >= deadline else over_budget(measure(), max_usd)
            if reason:
                return reason
    finally:
        # Also on Ctrl-C or a failed measurement: never leave a billed run behind.
        stop(process)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--task", choices=TASKS, required=True)
    parser.add_argument("--ref", required=True, help="git ref of the workflow version")
    parser.add_argument("--model", required=True, help="provider/model#variant")
    parser.add_argument("--out", type=Path, required=True, help="new directory for this run")
    parser.add_argument("--minutes", type=float, default=45, help="stop the run after this long")
    parser.add_argument("--max-usd", type=float, default=0.5, help="stop at this estimated cost")
    parser.add_argument("--compaction-buffer", type=int, help="override compaction.buffer for this run")
    parser.add_argument("--go", action="store_true", help="really run the model (costs money)")
    args = parser.parse_args(argv)
    out = args.out.resolve()
    if out.exists():
        parser.error(f"{out} already exists")
    project = prepare(args.task, args.ref, out, args.compaction_buffer)
    prompt = (BENCH / "tasks" / args.task / "prompt.md").read_text()
    command = ["opencode", "run", "--standalone", "--auto", "--format", "json", "--model", args.model,
               "--title", f"bench {args.task} {args.ref}", prompt]
    if not args.go:
        print(f"prepared {out}\nwould run in {project}: {' '.join(command[:-1])} <prompt>")
        return 0
    env = {**os.environ, "XDG_CONFIG_HOME": str(out / "config")}
    env.pop("OPENCODE_CONFIG", None)
    env.pop("OPENCODE_CONFIG_CONTENT", None)
    started = time.time()
    with open(out / "events.jsonl", "w") as events:
        status = watch(command, project, env, events, args.minutes, args.max_usd,
                       lambda: usage(out, project, started)["totals"])
    passed, detail = check(args.task, project)
    result = {"task": args.task, "ref": args.ref, "model": args.model, "compaction_buffer": args.compaction_buffer, "status": status,
              "verified": passed, "check_output": detail, "seconds": round(time.time() - started),
              "usage": usage(out, project, started)}
    (out / "result.json").write_text(json.dumps(result, indent=2))
    print(json.dumps({**result, "check_output": None, "usage": result["usage"]["totals"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
