"""Offline summary of the rotating ThreadOptimizer logs. No writes or process changes."""
import argparse
import sys
from collections import Counter, defaultdict
import json
from datetime import datetime
import math
from pathlib import Path
import re
from statistics import median


def parse_timestamp(value):
    try:
        date = datetime.strptime(value, "%Y-%m-%d %H:%M:%S,%f")
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Expected YYYY-MM-DD HH:MM:SS,mmm") from exc
    return date.strftime("%Y-%m-%d %H:%M:%S,%f")[:23]


HEADER = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d+) (\w+) (\d+) .*? - (.*)$")


def summarize(values):
    ordered = sorted(x for x in values if isinstance(x, (int, float)))
    if not ordered:
        return None
    return dict(n=len(ordered), minimum=ordered[0], median=median(ordered),
                p95=ordered[math.ceil(len(ordered) * .95) - 1], maximum=ordered[-1])


def peak_latency(sample):
    # V17.1 logged the last 15s average. V17.2 also keeps the worst 5s reading.
    values = (sample.get(k) for k in ("disk_peak_ms", "disk_read_latency_ms", "disk_write_latency_ms"))
    return max((v for v in values if isinstance(v, (int, float)) and math.isfinite(v) and v >= 0),
               default=None)


def _date(value):
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S,%f")


def _window(samples):
    fields = ("ram_percent", "commit_percent", "process_private_mib", "process_handles",
              "process_threads", "process_cpu_percent_normalized", "sample_duration_ms")
    result = {"samples": len(samples)}
    for field in fields:
        values = [v[field] for v in samples if isinstance(v.get(field), (int, float))]
        result[field] = round(median(values), 3) if values else None
    return result


def session_trends(samples):
    """Keep short sessions explicit. Never compare overlapping windows across restarts."""
    groups = []
    for s in samples:
        if (not groups or s.get("warmup") or groups[-1][-1]["pid"] != s["pid"]
                or not 0 <= (_date(s["at"]) - _date(groups[-1][-1]["at"])).total_seconds() <= 40):
            groups.append([])
        groups[-1].append(s)
    result = []
    for group in groups:
        active = [s for s in group if not s.get("warmup")]
        first, last = group[0]["at"], group[-1]["at"]
        start, finish = _date(first), _date(last)
        seconds = (finish - start).total_seconds()
        comparable = seconds >= 3600 and len(active) >= 2
        info = {"from": first, "to": last, "duration_minutes": round(seconds / 60, 1),
                "steady_samples": len(active), "disk_ge_50ms": sum((peak_latency(s) or 0) >= 50 for s in active),
                "memory_pressure": sum(s.get("memory_pressure") is True for s in active)}
        if comparable:
            info["first_30_min_medians"] = _window(
                [s for s in active if (_date(s["at"]) - start).total_seconds() < 1800])
            info["last_30_min_medians"] = _window(
                [s for s in active if (finish - _date(s["at"])).total_seconds() < 1800])
        result.append(info)
    return result


def disk_summary(samples):
    measured = [s for s in samples if peak_latency(s) is not None]
    slow = [s for s in measured if peak_latency(s) >= 50]
    worst = max(measured, key=peak_latency, default=None)
    result = {
        "measured_samples": len(measured), "ge_50ms": len(slow),
        "ge_250ms": sum(peak_latency(s) >= 250 for s in slow),
        "ge_50ms_without_memory_pressure": sum(s.get("memory_pressure") is False for s in slow),
        "observed_disk_pressure": sum(s.get("disk_pressure") is True for s in samples)
        if any("disk_pressure" in s for s in samples) else None,
    }
    if worst:
        result["worst"] = {key: worst.get(key) for key in (
            "at", "line", "disk_peak_ms", "disk_read_latency_ms", "disk_write_latency_ms",
            "system_read_latency_ms", "system_write_latency_ms", "disk_queue_avg",
            "paging_age_seconds", "cpu_percent", "ram_percent", "commit_percent", "memory_pressure")}
    return result


def marker_summary(markers, samples):
    result = []
    for at, session, observing in markers[-20:]:
        stamp = _date(at)
        # Include the next minute because a delayed counter may arrive after the click.
        near = [s for s in samples if s.get("session", s["pid"]) == session
                and -120 <= (_date(s["at"]) - stamp).total_seconds() <= 60]
        result.append({"at": at, "observing": observing, "samples": len(near), "disk": disk_summary(near),
                       "max_cpu_percent": max((s["cpu_percent"] for s in near if s.get("cpu_percent") is not None),
                                              default=None),
                       "min_commit_margin_mib": min((s["commit_available_mib"] for s in near
                                                      if s.get("commit_available_mib") is not None), default=None),
                       "memory_pressure_samples": sum(s.get("memory_pressure") is True for s in near)})
    return result


def replay(samples):
    """Evaluate only the decision logic against recorded timings, with no hooks or OS settings."""
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    from core.memory_policy import PressurePolicy

    policy = PressurePolicy()
    counts = Counter()
    previous_pid = None
    for s in samples:
        if s.get("warmup") or previous_pid != s["pid"]:
            policy = PressurePolicy()
        previous_pid = s["pid"]
        previous = policy.state
        limit = s.get("commit_limit_mib")
        total = s.get("commit_total_mib")
        remaining = limit - total if limit is not None and total is not None else None
        state = policy.evaluate(
            datetime.strptime(s["at"], "%Y-%m-%d %H:%M:%S,%f").timestamp(),
            s["ram_percent"], s.get("commit_percent"), available_mib=s["ram_available_mib"],
            headroom_mib=remaining, diagnostics=s.get("disk_pressure") is not True,
        )
        counts["active_samples"] += state.active
        counts["new_episodes"] += state.active and not previous.active
        counts["critical_samples"] += state.critical
        counts["critical_below_85_ram"] += state.critical and s["ram_percent"] < 85
        counts["diagnosis_requests"] += state.diagnose
        counts["cleanup_requests"] += state.cleanup
        if (s.get("commit_percent") or 0) >= 97 and not state.active:
            counts["missed_critical_commit"] += 1
    return counts


def relief_summary(events, samples):
    """Compare the first minute after a request to its own session, without inferring causality."""
    by_session = defaultdict(list)
    for sample in samples:
        by_session[sample["session"]].append((_date(sample["at"]), sample))
    recent, changes = [], []
    for index, item in enumerate(events):
        applied = item.get("result") == "applied"
        keep = index >= len(events) - 20
        if not applied and not keep:
            continue
        row = {key: item.get(key) for key in (
            "at", "action", "automatic", "result", "available_delta_mib", "rss_decrease_mib",
            "selected", "trimmed", "denied", "interrupted", "unavailable", "elapsed_ms", "trigger"
        )}
        if applied:
            start = _date(item["at"])
            nearby = []
            before = after = None
            for at, sample in by_session[item["session"]]:
                seconds = (at - start).total_seconds()
                if -20 <= seconds <= 0:
                    before = sample.get("ram_available_mib")
                if 0 < seconds <= 60:
                    nearby.append(sample)
                if 45 <= seconds <= 65:
                    after = sample.get("ram_available_mib")
            change = None
            if before is not None and after is not None:
                change = round(after - before, 1)
                changes.append(change)
            row["available_change_1min_mib"] = change
            row["following_minute"] = {
                "samples": len(nearby),
                "disk_peak_ms": max((v for s in nearby if (v := peak_latency(s)) is not None), default=None),
                "page_reads_per_sec": summarize(s.get("page_reads_per_sec") for s in nearby),
                "ram_available_mib": summarize(s.get("ram_available_mib") for s in nearby),
            }
        if keep:
            recent.append(row)
    return {
        "outcomes": Counter(r.get("result", "unknown") for r in events),
        "available_change_1min_mib": summarize(changes),
        "lower_available_after_1min": sum(change < 0 for change in changes),
        "last_20": recent,
    }


def analyze(directory: Path, until=None, *, since=None):
    files = sorted((p for p in directory.glob("thread_optimizer.log*")
                    if re.fullmatch(r"thread_optimizer\.log(?:\.\d+)?", p.name)),
                   key=lambda p: int(p.suffix[1:]) if p.suffix[1:].isdigit() else 0, reverse=True)
    events, issues, leaders, launches = Counter(), Counter(), Counter(), Counter()
    samples, diagnostics, invalid, recovered = [], [], 0, 0
    markers = []
    relief = []
    session_by_pid = Counter()
    complete_leaders = Counter()
    complete_peaks = defaultdict(float)
    apps = defaultdict(list)
    first = last = None
    for path in files:
        with path.open(encoding="utf-8", errors="replace") as stream:
            for number, line in enumerate(stream, 1):
                record = line.lstrip("\x00")
                match = HEADER.match(record)
                if not match:
                    invalid += 1
                    continue
                timestamp, level, pid, msg = match.groups()
                if (until and timestamp > until) or (since and timestamp < since):
                    continue
                if record != line:
                    recovered += 1
                first = first or timestamp
                last = timestamp
                key = msg.partition("=")[0].partition(" ")[0]
                if key in ("application_launch", "telemetry_worker_started"):
                    session_by_pid[pid] += 1
                session = (pid, session_by_pid[pid])
                if key == "slowdown_marker":
                    markers.append((timestamp, session, "observing=True" in msg))
                if key == "application_launch":
                    launches[msg.split("version=")[-1].split()[0]] += 1
                if msg.startswith("runtime_sample="):
                    try:
                        data = json.loads(msg.partition("=")[2])
                    except ValueError:
                        invalid += 1
                        continue
                    key = data.get("event", key)
                    data.update(at=timestamp, line=f"{path.name}:{number}", pid=pid, session=session)
                    if key == "runtime_sample":
                        samples.append(data)
                    elif key == "memory_relief":
                        relief.append(data)
                    elif key == "memory_pressure_diagnostic":
                        diagnostics.append(data)
                        for i, app in enumerate(data.get("top_apps_total", [])):
                            if i == 0:
                                leaders[app["name"]] += 1
                            name = app["name"]
                            amount = app.get("total_private_mib")
                            apps[name].append(amount)
                            if not data["scan_truncated"]:
                                if i == 0:
                                    complete_leaders[name] += 1
                                if amount is not None:
                                    complete_peaks[name] = max(complete_peaks[name], amount)
                events[key] += 1
                if level != "INFO":
                    issues[f"{level} {key}"] += 1
    if not samples:
        if markers or relief:
            return {"first": first, "last": last, "samples": 0, "events": events,
                    "memory_relief": relief_summary(relief, []),
                    "slowdown_markers": marker_summary(markers, [])}
        raise ValueError("No runtime samples in this time range")

    def fields(item):
        return {key: item.get(key) for key in (
            "at", "line", "ram_percent", "ram_available_mib", "commit_percent", "commit_total_mib",
            "commit_limit_mib", "process_private_mib", "cpu_percent", "sample_duration_ms")}
    def top(field):
        return fields(max(samples, key=lambda s: s.get(field) or 0))
    metrics = ["ram_percent", "ram_available_mib", "commit_percent", "commit_limit_mib",
               "process_cpu_percent_normalized", "process_rss_mib", "process_private_mib",
               "cpu_percent", "actual_interval_seconds", "sample_duration_ms", "swap_percent",
               "commit_available_mib", "pages_input_per_sec", "pages_output_per_sec", "page_reads_per_sec",
               "disk_read_latency_ms", "disk_write_latency_ms", "paging_age_seconds", "disk_peak_ms",
               "system_read_latency_ms", "system_write_latency_ms", "disk_queue_avg",
               "dpc_percent", "interrupt_percent", "dpc_peak_percent", "interrupt_peak_percent",
               "kernel_paged_mib", "kernel_nonpaged_mib",
               "disk_transfers_per_sec", "process_handles", "process_threads"]
    high_commit = [s for s in samples if (s.get("commit_percent") or 0) >= 90]
    blind = [s for s in high_commit if s["ram_percent"] < 85]
    return {
        "memory_relief": relief_summary(relief, samples),
        "policy_replay": replay(samples),
        "session_trends": session_trends(samples), "disk": disk_summary(samples),
        "slowdown_markers": marker_summary(markers, samples),
        "first": first, "last": last, "files": len(files), "events": events, "issues": issues,
        "invalid_lines": invalid, "recovered_nul_prefix": recovered,
        "launches": launches, "samples": len(samples),
        "observed_pressure_samples": sum(s.get("memory_pressure") is True for s in samples),
        "observed_critical_samples": sum(s.get("critical") is True for s in samples)
        if any("critical" in s for s in samples) else None,
        "ram_ge_85": sum(s["ram_percent"] >= 85 for s in samples),
        "commit_ge_90": len(high_commit), "commit_ge_95": sum(s["commit_percent"] >= 95 for s in high_commit),
        "commit_ge_90_ram_lt_85": len(blind), "max_ram": top("ram_percent"),
        "max_commit": top("commit_percent"), "max_collection": top("sample_duration_ms"),
        "steady": {k: summarize(s.get(k) for s in samples if not s.get("warmup")) for k in metrics},
        "diagnostics": len(diagnostics), "truncated": sum(bool(d["scan_truncated"]) for d in diagnostics),
        "access_denied_per_scan": summarize(d.get("access_denied_count") for d in diagnostics),
        "unavailable_per_scan": summarize(d.get("unavailable_count") for d in diagnostics),
        "scan_ms": summarize(s["scan_duration_ms"] for s in diagnostics),
        "leaders_completed_scans": complete_leaders, "peaks_completed_scans": complete_peaks,
        "leaders": leaders, "private_mib_when_ranked": {n: summarize(v) for n, v in apps.items()},
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--since", type=parse_timestamp, help="Inclusive start, YYYY-MM-DD HH:MM:SS,mmm")
    parser.add_argument("--until", type=parse_timestamp, help="Inclusive end, YYYY-MM-DD HH:MM:SS,mmm")
    args = parser.parse_args()
    if args.since and args.until and args.since > args.until:
        parser.error("--since must be earlier than or equal to --until")
    try:
        summary = analyze(args.directory, args.until, since=args.since)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(summary, indent=2, ensure_ascii=True))
