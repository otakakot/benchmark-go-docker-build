#!/usr/bin/env python3
"""Benchmark harness for otakakot/benchmark-go-docker-build.

Subcommands:
  collect   Collect job/step timings and parsed BuildKit cache events for a run.
  create    Create a benchmark branch + PR, wait for the run, collect it,
            optionally rerun the same PR and collect the warm attempt.
  main      Rerun an existing main-branch run N times and collect each attempt.
  summary   Rebuild bench/results/summary.csv and summary.md from collected JSON.

The repository's workflow is intentionally not modified; only branch commits
with the mutation under test are pushed.
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import statistics
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "bench"
DATA = BENCH / "results" / "data"
LOGS = BENCH / "results" / "logs"
STATE = BENCH / "results" / "state.json"
CONDITIONS = BENCH / "conditions.json"
REPO = os.environ.get("BENCH_REPO", "otakakot/benchmark-go-docker-build")
MAIN_RUN_ID = int(os.environ.get("BENCH_MAIN_RUN_ID", "47615977311"))

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\S+\s+")
BK_RE = re.compile(r"^#(\d+) (.*)$")
DONE_RE = re.compile(r"^DONE ([\d.]+)s$")


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def sh(args: list[str], check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(args, cwd=ROOT, text=True, capture_output=capture)
    if check and r.returncode != 0:
        raise SystemExit(f"command failed: {' '.join(args)}\n{r.stdout}\n{r.stderr}")
    return r


def gh(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return sh(["gh", *args], check=check)


def gh_json(*args: str):
    return json.loads(gh(*args).stdout)


def api(path: str):
    return gh_json("api", f"repos/{REPO}/{path}")


def load_conditions() -> dict:
    return json.loads(CONDITIONS.read_text())


def load_state() -> dict:
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {}


def save_state(state: dict) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n")


def iso_to_dt(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def seconds_between(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    return round((iso_to_dt(end) - iso_to_dt(start)).total_seconds(), 3)


# ---------------------------------------------------------------- mutations


def write_readme_marker(marker: str) -> None:
    path = ROOT / "README.md"
    path.write_text(path.read_text().rstrip("\n") + f"\n\n<!-- bench noop {marker} -->\n")


def write_source_marker(marker: str) -> None:
    path = ROOT / "main.go"
    text = path.read_text()
    needle = 'ctx.JSON(http.StatusOK, "ok")'
    replacement = f'ctx.JSON(http.StatusOK, "ok-{marker}")'
    if needle not in text:
        raise SystemExit(f"main.go: expected {needle!r}")
    path.write_text(text.replace(needle, replacement, 1))


def write_gomod_marker(marker: str) -> None:
    sh(["go", "mod", "edit", "-require=github.com/google/uuid@v1.6.0"])
    sh(["go", "mod", "download", "github.com/google/uuid"])


def write_dockerfile_marker(marker: str) -> None:
    path = ROOT / "docker/build/Dockerfile"
    text = path.read_text()
    needle = "    go mod download -x\n\n"
    if needle not in text:
        raise SystemExit("docker/build/Dockerfile: download RUN not found")
    inserted = needle + f'RUN echo "bench {marker}" > /tmp/bench-marker\n\n'
    path.write_text(text.replace(needle, inserted, 1))


MUTATIONS = {
    "noop": write_readme_marker,
    "source": write_source_marker,
    "gomod": write_gomod_marker,
    "dockerfile": write_dockerfile_marker,
}


def apply_mutation(kind: str, marker: str) -> list[str]:
    if kind not in MUTATIONS:
        raise SystemExit(f"unknown mutation: {kind}")
    MUTATIONS[kind](marker)
    if kind == "gomod":
        files = ["go.mod", "go.sum"]
    elif kind == "source":
        files = ["main.go"]
    elif kind == "dockerfile":
        files = ["docker/build/Dockerfile"]
    else:
        files = ["README.md"]
    sh(["git", "add", *files])
    sh(["git", "commit", "-m", f"bench: {kind} {marker}"])
    return files


# ------------------------------------------------------------------ gh runs


def find_pr_run(branch: str, timeout: int = 900) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        runs = gh_json(
            "run", "list", "--repo", REPO, "--branch", branch, "--limit", "10",
            "--json", "databaseId,status,conclusion,headSha,createdAt,event",
        )
        for run in runs:
            if run.get("event") == "pull_request":
                return run
        time.sleep(5)
    raise SystemExit(f"no pull_request run found for branch {branch}")


def wait_run(run_id: int, previous_attempt: int | None = None, timeout: int = 2400) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        info = api(f"actions/runs/{run_id}")
        if previous_attempt is not None and info["run_attempt"] <= previous_attempt:
            time.sleep(5)
            continue
        if info["status"] == "completed":
            return info
        time.sleep(8)
    raise SystemExit(f"timeout waiting for run {run_id}")


def rerun(run_id: int, previous_attempt: int) -> dict:
    gh("run", "rerun", str(run_id), "--repo", REPO)
    return wait_run(run_id, previous_attempt=previous_attempt)


# ------------------------------------------------------------------ parsing


def parse_logs(text: str) -> dict:
    jobs: dict[str, dict] = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        job, step, msg = parts[0], parts[1], "\t".join(parts[2:])
        msg = TS_RE.sub("", msg)
        entry = jobs.setdefault(job, {
            "steps": {},
            "buildkit": {},
            "cache_events": [],
            "context": [],
        })
        entry["steps"].setdefault(step, [])

        lower = msg.lower()
        if "cache restored from key:" in lower:
            key = msg.split("Cache restored from key:", 1)[1].strip()
            entry["cache_events"].append({"type": "restore-hit", "key": key})
        elif "cache not found for input keys:" in lower:
            keys = msg.split("Cache not found for input keys:", 1)[1].strip()
            entry["cache_events"].append({"type": "restore-miss", "keys": keys})
        elif "cache saved with key:" in lower:
            key = msg.split("Cache saved with key:", 1)[1].strip()
            entry["cache_events"].append({"type": "save", "key": key})
        elif "skip" in lower and "extraction" in lower:
            entry["cache_events"].append({"type": "skip-extraction"})
        elif "importing cache manifest" in lower:
            entry["cache_events"].append({"type": "gha-import"})
        elif "exporting to github actions cache" in lower:
            entry["cache_events"].append({"type": "gha-export"})
        if "transferring context:" in lower:
            entry["context"].append(msg.strip())

        match = BK_RE.match(msg)
        if not match:
            continue
        number = int(match.group(1))
        rest = match.group(2)
        step_entry = entry["buildkit"].setdefault(number, {})
        if rest.startswith("["):
            step_entry["desc"] = rest.strip()
        elif rest == "CACHED":
            step_entry["cached"] = True
        elif DONE_RE.match(rest):
            step_entry["done"] = float(DONE_RE.match(rest).group(1))
        elif rest.startswith("importing cache manifest"):
            step_entry["kind"] = "gha-import"
            step_entry["desc"] = rest.strip()
        elif rest.startswith("exporting to GitHub Actions Cache"):
            step_entry["kind"] = "gha-export"
            step_entry["desc"] = rest.strip()
        elif rest.startswith("transferring context"):
            step_entry["kind"] = "context"
            step_entry["desc"] = rest.strip()
    return jobs


def find_step(steps: list[dict], *names: str, prefix: str | None = None) -> dict | None:
    for step in steps:
        name = step.get("name", "")
        if name in names:
            return step
        if prefix and name.startswith(prefix):
            return step
    return None


def step_seconds(step: dict | None) -> float | None:
    if not step:
        return None
    return seconds_between(step.get("started_at"), step.get("completed_at"))


def buildkit_flags(buildkit: dict) -> dict:
    mod_cached = False
    build_cached = False
    cached_count = 0
    for entry in buildkit.values():
        desc = entry.get("desc", "")
        if entry.get("cached"):
            cached_count += 1
            if "go mod download" in desc:
                mod_cached = True
            if "go build" in desc:
                build_cached = True
    return {
        "cached_steps": cached_count,
        "gomod_cached": mod_cached,
        "gobuild_cached": build_cached,
    }


# ------------------------------------------------------------------ collect


def collect(run_id: int, condition: str, label: str | None = None, note: str = "") -> dict:
    info = api(f"actions/runs/{run_id}")
    attempt = info["run_attempt"]
    jobs_payload = api(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    jobs = jobs_payload["jobs"]

    log_lines = ""
    for _ in range(8):
        result = gh("run", "view", str(run_id), "--repo", REPO, "--log", check=False)
        if result.returncode == 0 and len(result.stdout) > 500:
            log_lines = result.stdout
            break
        time.sleep(10)

    parsed = parse_logs(log_lines)

    LOGS.mkdir(parents=True, exist_ok=True)
    log_path = LOGS / f"{run_id}-a{attempt}.log.gz"
    with gzip.open(log_path, "wt") as handle:
        handle.write(log_lines)

    job_records = []
    for job in jobs:
        steps = job.get("steps", [])
        build = find_step(steps, "Build Docker image")
        buildx = find_step(steps, "Set up Docker Buildx")
        restore = find_step(steps, prefix="Run actions/cache/restore") or find_step(steps, "Cache Docker cache mounts")
        save = find_step(steps, prefix="Run actions/cache/save") or find_step(steps, "Post Cache Docker cache mounts")
        host_go = find_step(steps, "Warm Go build cache for linux/amd64")
        inject = find_step(steps, "Inject Docker cache mounts")
        post_inject = find_step(steps, "Post Inject Docker cache mounts")
        download = find_step(steps, "Download Go modules")
        checkout = find_step(steps, "Checkout")
        setup_go = find_step(steps, "Set up Go")

        parsed_job = parsed.get(job["name"], {})
        events = parsed_job.get("cache_events", [])
        restore_events = [e for e in events if e["type"] in {"restore-hit", "restore-miss"}]
        restore_hit = None
        if any(e["type"] == "restore-hit" for e in restore_events):
            restore_hit = True
        elif any(e["type"] == "restore-miss" for e in restore_events):
            restore_hit = False

        flags = buildkit_flags(parsed_job.get("buildkit", {}))
        job_records.append({
            "name": job["name"],
            "conclusion": job.get("conclusion"),
            "started_at": job.get("started_at"),
            "completed_at": job.get("completed_at"),
            "seconds": seconds_between(job.get("started_at"), job.get("completed_at")),
            "steps": [
                {
                    "number": s.get("number"),
                    "name": s.get("name"),
                    "conclusion": s.get("conclusion"),
                    "seconds": seconds_between(s.get("started_at"), s.get("completed_at")),
                }
                for s in steps
            ],
            "build_seconds": step_seconds(build),
            "post_build_seconds": step_seconds(find_step(steps, "Post Build Docker image")),
            "setup_buildx_seconds": step_seconds(buildx),
            "setup_go_seconds": step_seconds(setup_go),
            "checkout_seconds": step_seconds(checkout),
            "cache_restore_seconds": step_seconds(restore),
            "cache_save_seconds": step_seconds(save),
            "host_go_build_seconds": step_seconds(host_go),
            "host_go_build_conclusion": host_go.get("conclusion") if host_go else None,
            "inject_seconds": step_seconds(inject),
            "post_inject_seconds": step_seconds(post_inject),
            "download_modules_seconds": step_seconds(download),
            "restore_hit": restore_hit,
            "restore_events": restore_events,
            "cache_save_events": [e for e in events if e["type"] == "save"],
            "skipped_extraction": any(e["type"] == "skip-extraction" for e in events),
            "gha_import": any(e["type"] == "gha-import" for e in events),
            "gha_export": any(e["type"] == "gha-export" for e in events),
            "buildkit": parsed_job.get("buildkit", {}),
            "buildkit_flags": flags,
            "context": parsed_job.get("context", []),
        })

    record = {
        "condition": condition,
        "label": label or condition,
        "note": note,
        "repo": REPO,
        "run_id": run_id,
        "run_attempt": attempt,
        "event": info.get("event"),
        "head_branch": info.get("head_branch"),
        "head_sha": info.get("head_sha"),
        "created_at": info.get("created_at"),
        "run_started_at": info.get("run_started_at"),
        "updated_at": info.get("updated_at"),
        "run_seconds": seconds_between(info.get("created_at"), info.get("updated_at")),
        "run_exec_seconds": seconds_between(info.get("run_started_at"), info.get("updated_at")),
        "conclusion": info.get("conclusion"),
        "url": info.get("html_url"),
        "log_file": str(log_path.relative_to(BENCH)),
        "jobs": job_records,
    }

    out_dir = DATA / condition
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{run_id}-a{attempt}.json"
    out_path.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n")

    log(f"collected {condition} run={run_id} attempt={attempt} -> {out_path.relative_to(ROOT)}")
    for job in job_records:
        log(
            f"  {job['name']:<12} job={job['seconds']}s build={job['build_seconds']}s "
            f"restore={'hit' if job['restore_hit'] else ('miss' if job['restore_hit'] is False else '-')} "
            f"gha_mod_cached={job['buildkit_flags']['gomod_cached']} "
            f"gha_build_cached={job['buildkit_flags']['gobuild_cached']}"
        )
    return record


# --------------------------------------------------------------- commands


def cmd_collect(args: argparse.Namespace) -> None:
    conditions = load_conditions()
    cond = conditions.get(args.condition, {})
    collect(args.run_id, args.condition, cond.get("label"), note=args.note)


def cmd_create(args: argparse.Namespace) -> None:
    conditions = load_conditions()
    if args.condition not in conditions:
        raise SystemExit(f"unknown condition {args.condition}")
    cond = conditions[args.condition]
    mutation = cond.get("mutation", "noop")
    batch = args.batch or datetime.now().strftime("%Y%m%d%H%M")
    slug = args.condition.lower().replace("_", "-")
    branch = f"bench/{slug}-{args.index}-{batch}"
    marker = f"{args.condition}-{args.index}-{batch}"

    status = sh(["git", "status", "--porcelain", "--untracked-files=no"]).stdout.strip()
    if status:
        raise SystemExit(f"tracked working tree changes present:\n{status}")

    sh(["git", "fetch", "origin", "main"])
    sh(["git", "switch", "-c", branch, "origin/main"])
    try:
        files = apply_mutation(mutation, marker)
        log(f"mutation {mutation} files={files}")
        sh(["git", "push", "-u", "origin", branch])

        body = "\n".join([
            f"bench-condition: {args.condition}",
            f"bench-label: {cond.get('label')}",
            f"bench-mutation: {mutation}",
            f"bench-batch: {batch}",
            f"bench-index: {args.index}",
            "",
            "Automated benchmark PR. Do not merge.",
        ])
        result = gh(
            "pr", "create", "--repo", REPO, "--base", "main", "--head", branch,
            "--title", f"bench: {args.condition} #{args.index} ({batch})",
            "--body", body, check=False,
        )
        if result.returncode != 0:
            raise SystemExit(f"gh pr create failed:\n{result.stdout}\n{result.stderr}")
        pr = gh_json("pr", "view", branch, "--repo", REPO, "--json", "number,url,state")
        log(f"PR #{pr['number']} {pr['url']}")

        run = find_pr_run(branch)
        run_id = int(run["databaseId"])
        log(f"run {run_id} ({run['status']})")
        wait_run(run_id)
        collect(run_id, args.condition, cond.get("label"), note=f"PR #{pr['number']} first run")

        if args.rerun:
            info = api(f"actions/runs/{run_id}")
            previous = info["run_attempt"]
            log(f"rerunning {run_id} (attempt {previous} -> {previous + 1})")
            rerun(run_id, previous)
            collect(
                run_id,
                args.rerun_condition or f"{args.condition}-warm",
                f"{cond.get('label')} (rerun)",
                note=f"PR #{pr['number']} rerun",
            )

        state = load_state()
        state.setdefault(batch, []).append({
            "condition": args.condition,
            "index": args.index,
            "branch": branch,
            "pr": pr["number"],
            "url": pr["url"],
            "run_id": run_id,
        })
        save_state(state)
    finally:
        sh(["git", "switch", "main"], check=False)


def cmd_main(args: argparse.Namespace) -> None:
    conditions = load_conditions()
    cond = conditions.get(args.condition, {})
    info = api(f"actions/runs/{args.run_id}")
    log(f"main run {args.run_id} current attempt={info['run_attempt']} status={info['status']}")
    if info["status"] != "completed":
        wait_run(args.run_id)
    for index in range(args.count):
        info = api(f"actions/runs/{args.run_id}")
        previous = info["run_attempt"]
        log(f"rerun main {args.run_id}: attempt {previous} -> {previous + 1} ({index + 1}/{args.count})")
        rerun(args.run_id, previous)
        collect(
            args.run_id,
            args.condition,
            cond.get("label"),
            note=f"main rerun {index + 1}/{args.count}",
        )


def cmd_rerun(args: argparse.Namespace) -> None:
    conditions = load_conditions()
    cond = conditions.get(args.condition, {})
    info = api(f"actions/runs/{args.run_id}")
    log(f"run {args.run_id} current attempt={info['run_attempt']} status={info['status']}")
    if info["status"] != "completed":
        wait_run(args.run_id)
    for index in range(args.count):
        info = api(f"actions/runs/{args.run_id}")
        previous = info["run_attempt"]
        log(f"rerun {args.run_id}: attempt {previous} -> {previous + 1} ({index + 1}/{args.count})")
        rerun(args.run_id, previous)
        collect(
            args.run_id,
            args.condition,
            cond.get("label"),
            note=f"rerun {index + 1}/{args.count}",
        )


def cmd_summary(args: argparse.Namespace) -> None:
    records = []
    for path in sorted(DATA.glob("*/*.json")):
        records.append(json.loads(path.read_text()))
    if not records:
        raise SystemExit("no collected data")

    rows = []
    for rec in records:
        for job in rec["jobs"]:
            rows.append({
                "condition": rec["condition"],
                "label": rec.get("label", ""),
                "run_id": rec["run_id"],
                "attempt": rec["run_attempt"],
                "event": rec.get("event", ""),
                "head_branch": rec.get("head_branch", ""),
                "job": job["name"],
                "job_seconds": job["seconds"],
                "build_seconds": job["build_seconds"],
                "setup_buildx_seconds": job["setup_buildx_seconds"],
                "cache_restore_seconds": job["cache_restore_seconds"],
                "cache_save_seconds": job["cache_save_seconds"],
                "host_go_build_seconds": job["host_go_build_seconds"],
                "inject_seconds": job["inject_seconds"],
                "post_inject_seconds": job["post_inject_seconds"],
                "download_modules_seconds": job["download_modules_seconds"],
                "restore_hit": "" if job["restore_hit"] is None else str(job["restore_hit"]).lower(),
                "gha_gomod_cached": str(job["buildkit_flags"]["gomod_cached"]).lower(),
                "gha_gobuild_cached": str(job["buildkit_flags"]["gobuild_cached"]).lower(),
                "cached_steps": job["buildkit_flags"]["cached_steps"],
                "skipped_extraction": str(job["skipped_extraction"]).lower(),
                "run_seconds": rec["run_seconds"],
                "note": rec.get("note", ""),
            })

    columns = list(rows[0].keys())
    csv_path = BENCH / "results" / "summary.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    with csv_path.open("w") as handle:
        handle.write(",".join(columns) + "\n")
        for row in rows:
            handle.write(",".join("" if row[c] is None else str(row[c]) for c in columns) + "\n")

    order = ["M-initial", "P0", "P0-warm", "C-pr-pre",
             "F-C-main-pre-copy", "F-warmup", "F-warmup-2", "F-warmup-3", "F-C-main", "F-M-warm", "F-C-pr",
             "F-P1", "F-P2", "F-P3", "F-P4", "F-P5", "F-P6"]
    condition_order = {name: i for i, name in enumerate(order)}
    job_order = ["build", "copy-build", "gha-cache", "cache-dance", "cache-from"]
    grouped: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        grouped.setdefault((row["condition"], row["job"]), []).append(row)

    def fmt(values: list[float]) -> str:
        values = [v for v in values if v is not None]
        if not values:
            return "-"
        if len(values) == 1:
            return f"{values[0]:.0f}"
        return f"{statistics.median(values):.0f} ({min(values):.0f}-{max(values):.0f})"

    md = ["# Benchmark summary", ""]
    md.append("`build` / `job` は秒。n>1 は中央値 (min-max)。")
    md.append("")
    md.append("## Docker build step (median, s)")
    md.append("")
    md.append("| condition | n | " + " | ".join(job_order) + " |")
    md.append("|---|---:" + "|---:" * len(job_order) + "|")
    conditions = sorted({row["condition"] for row in rows},
                        key=lambda c: (condition_order.get(c, 999), c))
    for condition in conditions:
        cols = []
        counts = []
        for job_name in job_order:
            values = [r["build_seconds"] for r in grouped.get((condition, job_name), [])]
            values = [v for v in values if v is not None]
            counts.append(len(values))
            cols.append(fmt(values))
        md.append(f"| {condition} | {max(counts) if counts else 0} | " + " | ".join(cols) + " |")
    md.append("")
    md.append("## Job total (median, s)")
    md.append("")
    md.append("| condition | n | " + " | ".join(job_order) + " |")
    md.append("|---|---:" + "|---:" * len(job_order) + "|")
    for condition in conditions:
        cols = []
        counts = []
        for job_name in job_order:
            values = [r["job_seconds"] for r in grouped.get((condition, job_name), [])]
            values = [v for v in values if v is not None]
            counts.append(len(values))
            cols.append(fmt(values))
        md.append(f"| {condition} | {max(counts) if counts else 0} | " + " | ".join(cols) + " |")
    md.append("")
    (BENCH / "results" / "summary.md").write_text("\n".join(md))

    log(f"wrote {csv_path.relative_to(ROOT)} ({len(rows)} rows)")
    log(f"wrote {(BENCH / 'results' / 'summary.md').relative_to(ROOT)}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("collect")
    p.add_argument("--run-id", type=int, required=True)
    p.add_argument("--condition", required=True)
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_collect)

    p = sub.add_parser("create")
    p.add_argument("--condition", required=True)
    p.add_argument("--index", type=int, required=True)
    p.add_argument("--batch", default="")
    p.add_argument("--rerun", action="store_true")
    p.add_argument("--rerun-condition", default="")
    p.set_defaults(func=cmd_create)

    p = sub.add_parser("main")
    p.add_argument("--condition", required=True)
    p.add_argument("--run-id", type=int, default=MAIN_RUN_ID)
    p.add_argument("--count", type=int, default=1)
    p.set_defaults(func=cmd_main)

    p = sub.add_parser("rerun")
    p.add_argument("--condition", required=True)
    p.add_argument("--run-id", type=int, required=True)
    p.add_argument("--count", type=int, default=1)
    p.set_defaults(func=cmd_rerun)

    p = sub.add_parser("summary")
    p.set_defaults(func=cmd_summary)

    return parser


def main() -> None:
    args = build_parser().parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
