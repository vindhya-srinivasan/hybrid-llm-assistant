#!/usr/bin/env python3
"""Summarize the 48-hour routing log export: requests per route/reason, success, latency.
Usage: python3 deploy/perf_summary.py evidence/routing.csv"""
import csv, math, statistics, sys
from collections import defaultdict
groups = defaultdict(list)
for r in csv.reader(open(sys.argv[1])):
    r = (r + [""] * 8)[:8]
    if r[1] != "route_result":
        continue
    groups[(r[3], r[5])].append((r[6] == "True", int(r[7]) if r[7].isdigit() else None))
print("| Route | Reason | Requests | Succeeded | Median latency (s) | p90 (s) |")
print("|---|---|---|---|---|---|")
for (target, reason), v in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
    lat = sorted(x[1] for x in v if x[1] is not None)
    med = statistics.median(lat) / 1000 if lat else 0
    p90 = lat[math.ceil(0.9 * len(lat)) - 1] / 1000 if lat else 0  # nearest-rank
    print(f"| {target} | {reason} | {len(v)} | {sum(x[0] for x in v)} | {med:.1f} | {p90:.1f} |")
