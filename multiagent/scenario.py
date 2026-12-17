"""Turn the existing config/*.yaml and data/*.csv files into a Scenario.

The formulas and the order of the random draws are those of functions/utils.py
and data/pods_dataset_generator.py, so a given seed produces the same workload
as the original generator.
"""
from __future__ import annotations

import csv
import math
import random
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
RESOURCES = ("cpu", "ram", "storage")
QOS_PRIORITY = {"guaranteed": 0, "burstable": 1, "besteffort": 2}
WORKLOAD_MODES = ("uniform", "mid_high", "high")


@dataclass(frozen=True)
class Request:
    id: str
    app: str
    qos: str            # guaranteed | burstable | besteffort
    origin: str         # operator whose customer sent the request
    arrival_ms: int
    ran_delay_ms: int
    demand: tuple       # (cpu cores, RAM MB, storage MB)
    data: int           # uplink + downlink volume, as in the YAML


@dataclass(frozen=True)
class Operator:
    id: str
    capacity: tuple     # (cpu cores, RAM MB, storage MB)
    selfish_ratio: float


class Scenario:
    """Static description of one episode: operators, links and requests."""

    def __init__(self, config: dict, requests: list, name: str = "", meta: dict = None):
        n = config["nodes_number"]
        self.name = name
        self.meta = dict(meta or {})
        self.epoch_ms = int(config["game_interval"] * 1000)
        self.requests = sorted(requests, key=lambda r: r.arrival_ms)
        self.operators = {}
        self._processing = {}
        self._links = {}
        for node in config["nodes_config"][:n]:
            op = node["id"]
            self.operators[op] = Operator(
                id=op,
                capacity=(config["cpus"] * n * node["CPU_percentage"],
                          config["memory"] * n * node["RAM_percentage"],
                          config["disk_size"] * node["storage_percentage"]),
                selfish_ratio=node["selfish-ratio"])
            for app in node["average-processing-delay"]:
                for qos in QOS_PRIORITY:
                    self._processing[op, app["pod-name"], qos] = app[qos[:2]]
            for link in node["connections"]:
                self._links[op, link["target_node"]] = (link["latency"], link["bandwidth"])

    def processing_ms(self, request: Request, host: str) -> int:
        return self._processing[host, request.app, request.qos]

    def transfer_ms(self, request: Request, host: str) -> int:
        if host == request.origin:
            return 0
        latency, bandwidth = self._links[request.origin, host]
        return math.ceil(latency + request.data / (bandwidth * 1000))

    def service_ms(self, request: Request, host: str) -> int:
        """Delay a truthful operator bids: inter-operator transfer + processing."""
        return self.processing_ms(request, host) + self.transfer_ms(request, host)


def load_config(name) -> dict:
    path = Path(name)
    if not path.exists():
        path = ROOT / "config" / (path.name if path.suffix else f"{path.name}.yaml")
    with open(path) as f:
        return yaml.safe_load(f)


def load_scenario(config="config-4", seed=None, mode="uniform", load=1.0, dataset=None,
                  epoch_ms=None) -> Scenario:
    """Build a scenario.

    config  : file of config/ ("config-4") or path to another YAML
    seed    : workload seed (default: reproductible_seed of the YAML)
    mode    : where requests arrive: uniform, mid_high (60% on the first operator), high (80%)
    load    : multiplier on the number of requests per interval
    epoch_ms: time between two decisions (default: game_interval of the YAML)
    dataset : replay an existing pods_dataset.csv instead of generating a workload
    """
    cfg = load_config(config)
    seed = cfg["reproductible_seed"] if seed is None else seed
    if epoch_ms:
        cfg["game_interval"] = epoch_ms / 1000
    if dataset:
        requests = _read_requests(cfg, dataset)
    else:
        requests = _generate_requests(cfg, seed, mode, load)
    unknown = {r.origin for r in requests} - {n["id"] for n in cfg["nodes_config"][:cfg["nodes_number"]]}
    if unknown:
        raise ValueError(f"Requests come from operators absent from {config}: {sorted(unknown)}")
    meta = {"config": str(config), "seed": seed, "mode": mode, "load": load,
            "dataset": str(dataset) if dataset else None}
    return Scenario(cfg, requests, name=Path(str(config)).stem, meta=meta)


def _make_request(cfg, start_s, name, app, qos, origin, ran_delay) -> Request:
    pod = next(p for p in cfg["pods_config"] if p["name"] == app)
    return Request(id=name, app=app, qos=qos, origin=origin,
                   arrival_ms=int(float(start_s) * 1000), ran_delay_ms=int(ran_delay),
                   demand=(pod["CPU"] / 1000, pod["RAM"], pod["storage"]),
                   data=pod["transmission_uplink"] + pod["transmission_downlink"])


def _read_requests(cfg, path) -> list:
    with open(path) as f:
        return [_make_request(cfg, r["start_time"], r["name"], r["type"], r["class"],
                              r["initial_name"], r["ran_delay"]) for r in csv.DictReader(f)]


@lru_cache(maxsize=None)
def _ran_measurements(filename) -> tuple:
    with open(ROOT / "data" / filename) as f:
        rows = [line.split(",") for line in f.readlines()[2:]]  # same slice as the original
    return tuple((int(r[11]), int(r[12])) for r in rows)        # load (kbps), latency (ms)


def _origin_weights(n, mode) -> list:
    if mode not in WORKLOAD_MODES:
        raise ValueError(f"mode must be one of {WORKLOAD_MODES}")
    if mode == "uniform" or n == 1:
        return [1 / n] * n
    first = {"mid_high": 0.6, "high": 0.8}[mode]
    return [first] + [(1 - first) / (n - 1)] * (n - 1)


def _generate_requests(cfg, seed, mode, load) -> list:
    rng = random.Random(seed)
    n = cfg["nodes_number"]
    nodes = [node["id"] for node in cfg["nodes_config"][:n]]
    weights = _origin_weights(n, mode)
    ran = _ran_measurements(cfg["ran_dataset"])
    requests, time_s = [], 1
    while time_s <= cfg["expe_duration"]:
        count = rng.randint(cfg["min_number_per_interval"], cfg["max_number_per_interval"])
        for _ in range(round(count * load)):
            pod = rng.choice(cfg["pods_config"])
            qos = rng.choice(["guaranteed", "burstable", "besteffort"])
            origin = rng.choices(nodes, weights=weights, k=1)[0]
            traffic, latency = rng.choice(ran)
            bits = pod["transmission_uplink"] + pod["transmission_downlink"]
            delay = math.ceil(bits / (traffic * 1000 / (8 * 1000)) + latency)
            name = f"{pod['name']}-{qos[:2]}-{len(requests) + 1}"
            requests.append(_make_request(cfg, time_s, name, pod["name"], qos, origin, delay))
        time_s += cfg["pods_interval"]
    return requests
