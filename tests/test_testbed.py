"""main.py and KubernetesCluster, on the in-memory cluster of tests/fake_kubernetes."""
import csv
import gzip
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests" / "fake_kubernetes")]

from multiagent import Action, FederationEnv, KubernetesCluster, Scenario, play  # noqa: E402
from multiagent.policies import Cooperative  # noqa: E402
from multiagent.scenario import load_config, load_scenario  # noqa: E402


@pytest.fixture
def testbed(tmp_path):
    """Copy of the repository with a short experiment; returns a function running main.py."""
    for folder in ("config", "data", "functions", "multiagent"):
        shutil.copytree(ROOT / folder, tmp_path / folder)
    shutil.copy(ROOT / "main.py", tmp_path)
    (tmp_path / "plots" / "results").mkdir(parents=True)
    config = {**load_config("config-2"), "expe_duration": 2, "game_interval": 0.1}
    (tmp_path / "config" / "temp-config.yaml").write_text(yaml.safe_dump(config))
    (tmp_path / "config" / "config.yaml").unlink()      # example file: must not be needed
    env = {**os.environ, "PYTHONPATH": str(ROOT / "tests" / "fake_kubernetes"),
           "FAKE_K8S_LOG": str(tmp_path / "pods.log")}
    subprocess.run([sys.executable, "pods_dataset_generator.py", "uniform"], cwd=tmp_path / "data",
                   env=env, check=True, capture_output=True)

    def run(*args, **variables):
        return subprocess.run([sys.executable, "main.py", *args], cwd=tmp_path, timeout=90,
                              env={**env, **variables}, capture_output=True, text=True)
    run.path = tmp_path
    run.requests = [r["name"] for r in csv.DictReader(open(tmp_path / "data" / "pods_dataset.csv"))]
    return run


def read_pods(testbed, experiment):
    return list(csv.DictReader(open(testbed.path / f"plots/results/data_pods_experiment_{experiment}.csv")))


@pytest.mark.parametrize("solution", ["cooperative", "selfish", "mono_selfish"])
def test_centralized_solutions_process_the_whole_dataset_once(testbed, solution):
    result = testbed("1", "--solution", solution)
    assert result.returncode == 0, result.stderr
    assert "Error" not in result.stdout and "Traceback" not in result.stderr
    assert sorted(r["pod_name"] for r in read_pods(testbed, 1)) == sorted(testbed.requests)


def test_agents_on_the_testbed(testbed):
    result = testbed("2", "--agents", "cooperative,underbid:0.5", "--payoff", "service", "--price", "0.4")
    assert result.returncode == 0, result.stderr
    assert "Error" not in result.stdout and "Traceback" not in result.stderr
    pods = [json.loads(line) for line in open(testbed.path / "pods.log")]
    data = list(csv.DictReader(open(testbed.path / "agents_data" / "requests.csv")))
    for experiment in ("1", "2"):
        rows = {r["request"]: r for r in data if r["episode"] == experiment}
        assert sorted(rows) == sorted(testbed.requests)
        assert {r["status"] for r in rows.values()} == {"served"}
        # The files of the testbed, the pods really created and the agents' data agree
        for pod in read_pods(testbed, experiment):
            row = rows.pop(pod["pod_name"])
            assert (pod["running_node"], pod["initial_node"]) == (row["host"], row["origin"])
            assert abs(int(pod["e2eDelay"]) - (int(row["finish_ms"]) - int(row["arrival_ms"]))) < 100
            assert 300 <= int(row["actual_ms"]) < 800      # the pods last 0.32 s
            assert int(pod["queuing_delay"]) >= 0 and int(pod["waiting_number"]) >= 1
        assert not rows
    assert Counter(p["name"] for p in pods) == Counter(2 * testbed.requests)
    hosts = {(r["request"], r["host"]) for r in data}
    assert {(p["name"], p["node"]) for p in pods} == hosts
    with gzip.open(testbed.path / "agents_data" / "decisions.jsonl.gz", "rt") as f:
        decisions = [json.loads(line) for line in f]
    assert {d["episode"] for d in decisions} == {1, 2}
    nodes = list(csv.DictReader(open(testbed.path / "plots/results/data_nodes_experiment_1.csv")))
    assert {n["node_name"] for n in nodes} == {"minikube", "minikube-m02"}


def test_calibrated_configuration_can_be_used(testbed):
    """The fake pods last 0.32 s, far from the 5 to 8 s of the YAML."""
    assert testbed("1", "--agents", "cooperative").returncode == 0
    result = subprocess.run([sys.executable, "-m", "multiagent.calibrate", "agents_data", "--min-samples", "1",
                             "--out", "config/temp-config.yaml"], cwd=testbed.path, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    config = yaml.safe_load((testbed.path / "config" / "temp-config.yaml").read_text())
    used = {(r["app"], r["qos"][:2]) for r in csv.DictReader(open(testbed.path / "agents_data" / "requests.csv"))}
    delays = [entry[qos] for node in config["nodes_config"] for entry in node["average-processing-delay"]
              for qos in ("gu", "bu", "be") if (entry["pod-name"], qos) in used]
    assert delays and all(250 < d < 600 for d in delays)
    assert testbed("1", "--agents", "cooperative").returncode == 0
    for r in csv.DictReader(open(testbed.path / "agents_data" / "requests.csv")):
        assert abs(int(r["predicted_ms"]) - int(r["actual_ms"])) < 250


def test_failed_pods_are_reported(testbed):
    result = testbed("1", "--agents", "cooperative", FAKE_K8S_FAIL="julius")
    assert result.returncode == 0, result.stderr
    for r in csv.DictReader(open(testbed.path / "agents_data" / "requests.csv")):
        assert r["status"] == ("failed" if "julius" in r["request"] else "served")
        assert r["on_time"] == ("False" if "julius" in r["request"] else "True")


def test_wrong_cluster_is_refused_and_cleaned(testbed):
    result = testbed("1", "--agents", "cooperative", FAKE_K8S_NODES="1")
    assert result.returncode != 0 and "operators without a node" in result.stderr


def short_scenario(tmp_path, seconds=1):
    config = {**load_config("config-2"), "expe_duration": seconds, "game_interval": 0.1,
              "results_file_pods": str(tmp_path / "pods.csv")}
    requests = [r for r in load_scenario("config-2").requests if r.arrival_ms <= seconds * 1000]
    return config, Scenario(config, requests, meta={"seed": 0})


def test_late_agent_does_not_block_the_federation(tmp_path):
    config, scenario = short_scenario(tmp_path)

    def slow(obs):
        time.sleep(1)
        return Action()
    missed = Counter()

    def count(observations, payoffs, info, traces):
        for op, trace in traces.items():
            missed[op] += trace["missed"]
            if trace["missed"]:
                assert info["actions"][op].bids == {}
    env = FederationEnv(cluster=KubernetesCluster(config))
    federation, _ = play(env, scenario, {"minikube": slow, "minikube-m02": Cooperative()}, count,
                         timeout_s=0.2)
    assert missed["minikube"] > 0 and missed["minikube-m02"] == 0
    assert federation["satisfaction"] == 1


def test_time_runs_while_agents_think(tmp_path):
    config, scenario = short_scenario(tmp_path, seconds=2)
    env = FederationEnv(cluster=KubernetesCluster(config))

    def thinking(obs):
        time.sleep(0.6)
        return Action()
    play(env, scenario, {"minikube": thinking, "minikube-m02": Cooperative()})
    assert min(o.decided_ms - o.request.arrival_ms for o in env.outcomes) >= 600


def test_errors_of_agents_and_lost_pods_surface(tmp_path, monkeypatch):
    config, scenario = short_scenario(tmp_path)

    def broken(obs):
        raise RuntimeError("agent down")
    with pytest.raises(RuntimeError, match="agent down"):
        play(FederationEnv(cluster=KubernetesCluster(config)), scenario,
             {"minikube": broken, "minikube-m02": Cooperative()}, timeout_s=5)

    monkeypatch.setenv("FAKE_K8S_SECONDS", "1000")
    with pytest.raises(TimeoutError, match="still running"):
        play(FederationEnv(cluster=KubernetesCluster(config, stall_s=1)), scenario,
             {op: Cooperative() for op in scenario.operators})


def test_warmup_waits_for_the_warmup_pod_of_every_node(monkeypatch):
    """Each completed pod sends several events, and the pods of the previous experiment may still
    be terminating: neither must end the warm up before every node has run its pod."""
    from kubernetes import client
    from functions import watcher
    from functions.warmup import create_pod, get_pod_template
    monkeypatch.setattr(watcher, "load_config", lambda name: {"namespace": "expe"})
    api = client.CoreV1Api()
    api.create_namespaced_pod("expe", {"metadata": {"name": "aeneas-pod-gu-1"}, "spec": {"nodeName": "minikube"}})
    time.sleep(0.5)
    api.delete_namespaced_pod("aeneas-pod-gu-1", "expe")      # previous experiment, terminating
    done = threading.Event()
    threading.Thread(target=lambda: (watcher.warmup_watcher(), done.set()), daemon=True).start()
    for node in ("minikube", "minikube-m02"):
        assert not done.is_set()
        create_pod(api, "expe", node, get_pod_template())
        time.sleep(0.6)     # both "Succeeded" events of this pod are sent
    assert done.wait(5)


@pytest.fixture(autouse=True)
def empty_cluster():
    from kubernetes import client
    client.PODS.clear()
