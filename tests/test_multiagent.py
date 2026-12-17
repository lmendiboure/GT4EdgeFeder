"""python3 -m pytest tests     (needs PyYAML and pytest, not Kubernetes)"""
import csv
import gzip
import importlib.util
import json
import random
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "tests" / "fake_kubernetes")]

from multiagent import Action, FederationEnv, ServicePayoff, load_scenario, play  # noqa: E402
from multiagent import generate, metagame  # noqa: E402
from multiagent.llm import LLMPolicy, http_backend, parse_answer  # noqa: E402
from multiagent.policies import Cooperative, Selfish, make_policy  # noqa: E402
from multiagent.scenario import load_config  # noqa: E402

CONFIGS = ["config-2", "config-3", "config-4", "config-5", "config-6", "config-8"]


# ------------------------------------------------- parity with the original code

@pytest.fixture(scope="module")
def original():
    """functions/nodes_manager.py, with tests/fake_kubernetes in place of the kubernetes package."""
    from functions import nodes_manager
    return nodes_manager


class StableList(list):
    """The original selectors remove items from the list they iterate on, which skips the
    request following each placement. Iterating on a copy removes that side effect."""

    def __iter__(self):
        return iter(list(super().__iter__()))


@pytest.mark.parametrize("config", CONFIGS)
@pytest.mark.parametrize("selector", ["cooperative", "selfish"])
def test_same_placements_as_original(original, monkeypatch, config, selector):
    cfg, rng, compared = load_config(config), random.Random(1), 0
    for trial in range(30):
        scenario = load_scenario(config, seed=trial)
        env = FederationEnv(order="arrival",
                            rule="origin_first" if selector == "selfish" else "lowest_delay")
        env.reset(scenario)
        env.pool = rng.sample(scenario.requests, 40)
        env.pool.sort(key=lambda r: r.arrival_ms)
        usage = {op: [rng.choice([0, rng.random() * 50]) for _ in range(3)] for op in env.agents}
        env.used = {op: [u / 100 * c for u, c in zip(usage[op], scenario.operators[op].capacity)]
                    for op in env.agents}

        placed = {}
        monkeypatch.setattr(original, "get_nodes_utilization", lambda *a, **k: (
            {op: u[2] for op, u in usage.items()}, {op: u[0] for op, u in usage.items()},
            {op: u[1] for op, u in usage.items()}))
        monkeypatch.setattr(original, "launch_pod", lambda cfg, node, pod, api, arrival:
                            placed.__setitem__(pod["name"], node))
        pods = StableList([["0", r.id, r.app, r.qos, r.origin, r.ran_delay_ms, "t"] for r in env.pool])
        if selector == "cooperative":
            original.multi_parameter_cooperative_node_selector(pods, env.agents, cfg, None)
            policies = {op: Cooperative() for op in env.agents}
        else:
            original.multi_parameter_partial_selfish_node_selector(pods, env.agents, cfg, None)
            policies = {op: Selfish(o.selfish_ratio) for op, o in scenario.operators.items()}

        # On equal delays the original keeps the YAML order, we hash as in the paper: align them.
        monkeypatch.setattr("multiagent.env._tie_break", lambda op, _: env.agents.index(op))
        _, _, _, info = env.step({op: p(obs) for (op, p), obs in
                                  zip(policies.items(), env.observe().values())})
        assert {o.request.id: o.host for o in info["allocated"]} == placed
        compared += len(placed)
    # In config-5, half of an operator's RAM (3.2 GB) is less than any request needs: with the
    # selfish ratio of 0.5, neither the original code nor this one can place anything.
    assert compared == 0 if (config, selector) == ("config-5", "selfish") else compared > 20


@pytest.mark.parametrize("config", CONFIGS)
@pytest.mark.parametrize("mode", ["uniform", "mid_high", "high"])
def test_same_workload_as_original_generator(original, monkeypatch, config, mode):
    import functions.utils
    monkeypatch.setitem(sys.modules, "utils", functions.utils)
    spec = importlib.util.spec_from_file_location("generator", ROOT / "data/pods_dataset_generator.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    rows = []
    monkeypatch.setattr(module, "load_config", lambda _: load_config(config))
    monkeypatch.setattr(module, "clean_csv", lambda _: None)
    monkeypatch.setattr(module, "write_to_csv", lambda _, row: rows.append(row))
    monkeypatch.setattr("builtins.print", lambda *a: None)
    module.generate_pods_dataset(mode)
    ours = [[r.arrival_ms // 1000, r.id, r.app, r.qos, r.origin, r.ran_delay_ms]
            for r in load_scenario(config, mode=mode).requests]
    assert ours == rows[1:]


# --------------------------------------------------------------- game mechanics

@pytest.mark.parametrize("config", CONFIGS)
@pytest.mark.parametrize("spec", ["cooperative", "selfish", "local_only", "underbid:0.2",
                                  "reciprocal", "random"])
def test_episode_invariants(config, spec):
    scenario = load_scenario(config, seed=3, load=1.5)
    env = FederationEnv(max_pool=20 if config == "config-8" else None)

    def check(observations, payoffs, info, traces):
        for op, used in info["utilization"].items():
            assert all(0 <= u < 1 for u in used.values())
            expected = [sum(o.request.demand[k] for o in env.running.values() if o.host == op) for k in range(3)]
            assert env.used[op] == pytest.approx(expected)

    policies = {op: make_policy(spec, o) for op, o in scenario.operators.items()}
    federation, rows = play(env, scenario, policies, check)
    assert sorted(o.request.id for o in env.outcomes) == sorted(r.id for r in scenario.requests)
    assert sum(r["requests"] for r in rows.values()) == len(scenario.requests)
    assert federation["welfare"] == pytest.approx(sum(r["payoff"] for r in rows.values()))


def test_episodes_are_reproducible():
    def run():
        env, scenario = FederationEnv(), load_scenario("config-4", seed=7)
        play(env, scenario, {op: make_policy("random", seed=i) for i, op in enumerate(scenario.operators)})
        return env.outcomes
    assert run() == run()


def test_announced_delay_decides_the_winner_not_the_real_service_time():
    scenario = load_scenario("config-4", seed=0)
    env = FederationEnv()
    obs = env.reset(scenario)
    r = env.pool[0]
    slowest = max(env.agents, key=lambda op: scenario.service_ms(r, op))
    _, _, _, info = env.step({op: Action({r.id: 0.0 if op == slowest else 1e6}) for op in obs})
    (o,) = info["allocated"]
    assert o.host == slowest
    while o.status == "running":
        env.step({op: Action({}) for op in obs})
    assert o.finish_ms - o.decided_ms == scenario.processing_ms(r, slowest)
    assert o.e2e_ms == r.ran_delay_ms + o.decided_ms - r.arrival_ms + scenario.service_ms(r, slowest)


def test_observation_does_not_leak_private_state_of_peers():
    scenario = load_scenario("config-4", seed=0)
    env = FederationEnv()
    env.reset(scenario)
    before = env.observe()["minikube"]
    env.used["minikube-m02"] = [c / 2 for c in scenario.operators["minikube-m02"].capacity]
    assert env.observe()["minikube"] == before


def test_service_payoff():
    scenario = load_scenario("config-4", seed=0)
    env = FederationEnv(ServicePayoff(value=1, cost=0.3, price=0.5))
    env.reset(scenario)
    r = env.pool[0]
    peer = next(op for op in env.agents if op != r.origin)
    _, pay, _, info = env.step({op: Action({r.id: 1.0} if op == peer else {}) for op in env.agents})
    assert (pay[r.origin], pay[peer]) == (pytest.approx(-0.5), pytest.approx(0.2))     # at launch
    (o,) = info["allocated"]
    while o.status == "running":
        _, pay, _, _ = env.step({op: Action({}) for op in env.agents})
    assert o.on_time and (pay[r.origin], pay[peer]) == (1, 0)                          # at completion


def test_utilization_payoff_is_the_resource_time_used():
    scenario = load_scenario("config-4", seed=0)
    env = FederationEnv()
    env.reset(scenario)
    r = env.pool[0]
    done, total = False, 0
    while not done:
        _, pay, done, _ = env.step({op: Action({r.id: 1} if op == "minikube" and r in env.pool else {})
                                    for op in env.agents})
        total += pay["minikube"]
        assert pay["minikube-m02"] == 0
    epochs = -(-scenario.processing_ms(r, "minikube") // scenario.epoch_ms)
    share = sum(d / c for d, c in zip(r.demand, scenario.operators["minikube"].capacity)) / 3
    assert total == pytest.approx(share * epochs)


@pytest.mark.parametrize("action", [Action({"nope": 1.0}), Action(local_share=1.2),
                                    Action(federated_share=float("nan"))])
def test_invalid_actions_are_rejected(action):
    env = FederationEnv()
    obs = env.reset(load_scenario("config-2", seed=0))
    with pytest.raises(ValueError):
        env.step({op: action for op in obs})


# -------------------------------------------------------------------- metagame

def test_metagame_on_known_games():
    s = ["C", "D"]
    prisoners = {("C", "C"): (3, 3), ("C", "D"): (0, 5), ("D", "C"): (5, 0), ("D", "D"): (1, 1)}
    assert metagame.pure_nash(prisoners, s) == [("D", "D")]
    assert metagame.exact_potential_gap(prisoners, s) == 0      # PD has an exact potential...
    assert metagame.welfare_potential_gap(prisoners, s) > 0     # ...which is not the welfare
    pennies = {("C", "C"): (1, -1), ("C", "D"): (-1, 1), ("D", "C"): (-1, 1), ("D", "D"): (1, -1)}
    assert metagame.pure_nash(pennies, s) == []
    assert metagame.exact_potential_gap(pennies, s) == 8


# ------------------------------------------------------------------------- LLM

def test_parse_answer():
    obs = FederationEnv().reset(load_scenario("config-2", seed=0))["minikube"]
    a, b = obs["pool"][0], obs["pool"][1]
    action, reason = parse_answer('Sure!\n```json\n{"reason": "ok", "bids": "truthful", "skip": ["%s"],'
                                  ' "federated_share": 0.25}\n```' % a["id"], obs)
    assert a["id"] not in action.bids and action.bids[b["id"]] == b["my_delay_ms"]
    assert (action.local_share, action.federated_share, reason) == (1.0, 0.25, "ok")
    for bad in ("no json", "{", '{"bids": {"ghost": 1}}', '{"local_share": 3}',
                '{"bids": {"%s": -5}}' % a["id"], '{"bids": {"%s": NaN}}' % a["id"]):
        with pytest.raises(ValueError):
            parse_answer(bad, obs)


@pytest.mark.parametrize("answer", ["[1]", '{"bids": 3}', '{"bids": null}', '{"bids": ["x"]}', "", None,
                                    '{"local_share": null}', '{"skip": 5}'])
def test_unusable_answers_are_flagged_and_do_not_crash(answer):
    env = FederationEnv()
    obs = env.reset(load_scenario("config-2", seed=0))
    policy = LLMPolicy(lambda prompt: answer)
    env.step({op: policy(o) for op, o in obs.items()})
    assert policy.last["error"]


def test_generate_with_an_http_llm(tmp_path, monkeypatch):
    prompts = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            prompts.append(body["messages"][0]["content"])
            text = '{"reason": "share", "bids": "truthful"}' if len(prompts) % 5 else "I refuse"
            answer = json.dumps({"choices": [{"message": {"content": text}}]}).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("LLM_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    monkeypatch.setenv("LLM_MODEL", "stub")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    generate.main(["--config", "config-2", "--episodes", "1", "--agents", "llm,reciprocal",
                   "--payoff", "service", "--price", "0.4", "--max-pool", "10", "--out", str(tmp_path)])
    server.shutdown()
    with gzip.open(tmp_path / "decisions.jsonl.gz", "rt") as f:
        rows = [json.loads(line) for line in f]
    llm = [r for r in rows if r["policy"] == "llm"]
    assert len(llm) == len(prompts) == len(rows) / 2
    assert "you pay 0.3" in prompts[0] and "pays 0.4" in prompts[0]
    assert sum(r["llm"]["error"] is not None for r in llm) == len(prompts) // 5
    assert all(len(r["observation"]["pool"]) <= 10 for r in rows)
    total = sum(r["payoff"] for r in llm)
    with open(tmp_path / "operators.csv") as f:
        assert float(next(csv.DictReader(f))["payoff"]) == pytest.approx(total)


def test_http_backend_needs_a_configuration(monkeypatch):
    for name in ("LLM_MODEL", "LLM_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ValueError):
        http_backend()
