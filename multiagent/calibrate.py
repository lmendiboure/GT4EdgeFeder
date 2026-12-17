"""Correct the average-processing-delay of a configuration with the delays measured on the testbed.

    python3 main.py 1 --agents cooperative --out data_coop
    python3 -m multiagent.calibrate data_coop --out config/config-4-calibrated.yaml
    cp config/config-4-calibrated.yaml config/temp-config.yaml      # used by the next experiments

The delays depend on the machine, and the operators bid with them. By default, one factor per
application and class is applied to all the operators, which keeps the differences between
operators chosen in the YAML. With --per-operator, each operator gets its own measured delays:
on a single machine all the nodes share the same hardware, so expect them to look alike.
"""
from __future__ import annotations

import argparse
import copy
import csv
import json
from collections import defaultdict
from pathlib import Path
from statistics import median

import yaml

from .scenario import QOS_PRIORITY


def read_measures(folders):
    """Configuration of the runs and [(operator, application, class, processing time in ms)]."""
    config, measures = None, []
    for folder in map(Path, folders):
        settings = json.loads((folder / "run.json").read_text())["config"]
        if not isinstance(settings, dict):
            raise SystemExit(f"{folder} was generated off-line: its delays are those of the YAML")
        if config and settings["nodes_config"] != config["nodes_config"]:
            raise SystemExit(f"{folder} was not recorded with the same configuration as {folders[0]}")
        config = settings
        with open(folder / "requests.csv") as f:
            measures += [(r["host"], r["app"], r["qos"], int(r["finish_ms"]) - int(r["decided_ms"]))
                         for r in csv.DictReader(f) if r["status"] == "served"]
    return config, measures


def calibrate(config, measures, per_operator=False, min_samples=5):
    """New configuration and {(operator, application, class): number of measures used}. Delays
    with fewer than min_samples measures are left unchanged."""
    old = delays(config)
    groups = defaultdict(list)
    for op, app, qos, ms in measures:
        groups[(op if per_operator else None, app, qos)].append(ms / old[op, app, qos])
    new, used = copy.deepcopy(config), {}
    for node in new["nodes_config"]:
        for entry in node["average-processing-delay"]:
            for qos in QOS_PRIORITY:
                ratios = groups[(node["id"] if per_operator else None, entry["pod-name"], qos)]
                used[node["id"], entry["pod-name"], qos] = len(ratios)
                if len(ratios) >= min_samples:
                    entry[qos[:2]] = round(entry[qos[:2]] * median(ratios))
    return new, used


def delays(config):
    return {(node["id"], entry["pod-name"], qos): entry[qos[:2]]
            for node in config["nodes_config"] for entry in node["average-processing-delay"]
            for qos in QOS_PRIORITY}


def error(config, measures):
    """Median gap between the delays of the configuration and the measures."""
    table = delays(config)
    return median(abs(ms / table[op, app, qos] - 1) for op, app, qos, ms in measures)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("data", nargs="+", help="folders written by main.py --agents")
    parser.add_argument("--out", required=True, help="configuration to write")
    parser.add_argument("--per-operator", action="store_true")
    parser.add_argument("--min-samples", type=int, default=5)
    args = parser.parse_args(argv)

    config, measures = read_measures(args.data)
    if not measures:
        raise SystemExit("no served request in these folders")
    new, used = calibrate(config, measures, args.per_operator, args.min_samples)
    Path(args.out).write_text(
        f"# Written by multiagent.calibrate from {', '.join(args.data)} ({len(measures)} requests)\n"
        + yaml.safe_dump(new, sort_keys=False))

    before, after = delays(config), delays(new)
    for key in before:
        note = "" if used[key] >= args.min_samples else "  (not enough measures, unchanged)"
        print(f"{key[0]:14s} {key[1]:12s} {key[2]:11s} {before[key]:6d} -> {after[key]:6d} ms{note}")
    print(f"Median error: {error(config, measures):.1%} -> {error(new, measures):.1%} "
          f"on {len(measures)} requests. Written to {args.out}")


if __name__ == "__main__":
    main()
