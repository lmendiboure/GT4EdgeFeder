"""Play episodes with a set of agents and record them: shared by main.py (Minikube) and
multiagent/generate.py (off-line)."""
from __future__ import annotations

import csv
import gzip
import json
import random
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

import yaml

from .env import Action, FederationEnv, ServicePayoff, UtilizationPayoff
from .llm import LLMPolicy, objective_for
from .policies import make_policy, policy_name


# ------------------------------------------------------------------- decisions

class Agents:
    """Ask every operator for its action.

    timeout_s: as in the protocol of the paper, bids received too late are ignored: the
    operator does not bid at this epoch. It is asked again once it has finished answering.
    parallel : one thread per operator (implied by timeout_s)
    """

    def __init__(self, policies, timeout_s=None, parallel=False):
        self.policies, self.timeout_s = policies, timeout_s
        self.threads = ({op: ThreadPoolExecutor(1) for op in policies}
                        if parallel or timeout_s else None)
        self.late = {}

    def decide(self, observations):
        """Returns {operator: Action} and {operator: {"decision_ms", "missed", "llm"}}."""
        if self.threads is None:
            answers = {op: self._ask(op, obs) for op, obs in observations.items()}
        else:
            for op in [op for op, future in self.late.items() if future.done()]:
                self.late.pop(op).result()      # too late to be used, but errors must surface
            futures = {op: self.threads[op].submit(self._ask, op, obs)
                       for op, obs in observations.items() if op not in self.late}
            done, _ = wait(futures.values(), timeout=self.timeout_s)
            self.late.update({op: f for op, f in futures.items() if f not in done})
            answers = {op: f.result() for op, f in futures.items() if f in done}
        actions, traces = {}, {}
        for op in observations:
            missed = (Action(bids={}), {"decision_ms": None, "missed": True, "llm": None})
            actions[op], traces[op] = answers.get(op, missed)
        return actions, traces

    def _ask(self, op, observation):
        start = time.monotonic()
        action = self.policies[op](observation)
        return action, {"decision_ms": round((time.monotonic() - start) * 1000, 1),
                        "missed": False, "llm": getattr(self.policies[op], "last", None)}

    def close(self):
        for thread in (self.threads or {}).values():
            thread.shutdown(wait=False, cancel_futures=True)


def play(env, scenario, policies, on_step=None, timeout_s=None, parallel=False):
    """Run one episode. policies: {operator: callable(observation) -> Action}."""
    if set(policies) != set(scenario.operators):
        raise ValueError(f"one policy per operator expected: {sorted(scenario.operators)}")
    agents = Agents(policies, timeout_s, parallel)
    try:
        observations, done = env.reset(scenario), not scenario.requests
        while not done:
            actions, traces = agents.decide(observations)
            following, payoffs, done, info = env.step(actions)
            if on_step:
                on_step(observations, payoffs, info, traces)
            observations = following
    finally:
        agents.close()
        env.cluster.stop()
    return env.summary()


# ------------------------------------------------------------------- recording

class Recorder:
    """Writes the data as the episodes go, see multiagent/README.md for the files."""

    def __init__(self, out, settings):
        self.out = Path(out)
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "run.json").write_text(json.dumps(settings, indent=2, default=str))
        self.decisions = gzip.open(self.out / "decisions.jsonl.gz", "wt")
        self.tables, self.invalid, self.missed, self.satisfaction = {}, 0, 0, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.decisions.close()
        for file, _ in self.tables.values():
            file.close()

    def step(self, episode, names, observations, payoffs, info, traces):
        for op, obs in observations.items():
            action, trace = info["actions"][op], traces[op]
            self.missed += trace["missed"]
            self.invalid += bool(isinstance(trace["llm"], dict) and trace["llm"].get("error"))
            self.decisions.write(json.dumps({
                "episode": episode, "epoch": obs["epoch"], "operator": op, "policy": names[op],
                "observation": obs,
                "action": {"bids": action.bids, "local_share": action.local_share,
                           "federated_share": action.federated_share},
                "won": [o.request.id for o in info["allocated"] if o.host == op],
                "payoff": payoffs[op], **trace}) + "\n")

    def episode(self, episode, names, env, federation, rows):
        self.satisfaction.append(federation["satisfaction"])
        self._write("episodes", {"episode": episode, "seed": env.scenario.meta["seed"], **federation})
        for op, row in rows.items():
            self._write("operators", {"episode": episode, "operator": op, "policy": names[op], **row})
        for o in env.outcomes:
            r = o.request
            predicted = env.scenario.service_ms(r, o.host) if o.host else None
            self._write("requests", {
                "episode": episode, "request": r.id, "app": r.app, "qos": r.qos, "origin": r.origin,
                "status": o.status, "host": o.host, "arrival_ms": r.arrival_ms,
                "decided_ms": o.decided_ms, "finish_ms": o.finish_ms, "ran_delay_ms": r.ran_delay_ms,
                "announced_ms": o.announced_ms, "predicted_ms": predicted,
                "actual_ms": (env.scenario.transfer_ms(r, o.host) + o.finish_ms - o.decided_ms
                              if o.status == "served" else None),
                "e2e_ms": o.e2e_ms, "on_time": o.on_time})
        for file, _ in self.tables.values():
            file.flush()

    def _write(self, table, row):
        if table not in self.tables:
            file = open(self.out / f"{table}.csv", "w", newline="")
            self.tables[table] = file, csv.DictWriter(file, row.keys())
            self.tables[table][1].writeheader()
        self.tables[table][1].writerow(row)

    def report(self):
        n = len(self.satisfaction)
        mean = sum(s or 0 for s in self.satisfaction) / n
        print(f"{n} episodes written to {self.out}/ (mean satisfaction {mean:.1%})")
        if self.invalid:
            print(f"WARNING: {self.invalid} unusable LLM answers were replaced by truthful bids "
                  "(rows of decisions.jsonl.gz with llm.error set)")
        if self.missed:
            print(f"WARNING: {self.missed} decisions came too late and count as no bid "
                  "(rows of decisions.jsonl.gz with missed = true)")


def run_episode(env, scenario, specs, recorder, episode=0, seed=0, shuffle=False, timeout_s=None):
    """Play and record one episode with the policies described by specs (see parse_agents)."""
    specs = assign(specs, list(scenario.operators), shuffle, seed)
    names = {op: policy_name(spec) for op, spec in specs.items()}
    policies = {op: make_policy(spec, scenario.operators[op], seed * 1000 + i)
                for i, (op, spec) in enumerate(specs.items())}
    llms = [p for p in policies.values() if isinstance(p, LLMPolicy)]
    for policy in llms:
        policy.objective = policy.objective or objective_for(env.payoff)
    result = play(env, scenario, policies, lambda *step: recorder.step(episode, names, *step),
                  timeout_s, parallel=bool(llms))
    recorder.episode(episode, names, env, *result)


def parse_agents(text):
    """Value of --agents: policies separated by commas, or a YAML file {operator: policy}."""
    if not text.endswith((".yaml", ".yml")):
        return text.split(",")
    agents = yaml.safe_load(Path(text).read_text())
    if not isinstance(agents, dict):
        raise SystemExit(f"{text}: one 'operator: policy' entry per operator expected")
    return agents


def assign(specs, operators, shuffle=False, seed=0):
    """{operator: policy}: as in the agents file, one for all, one per operator, or drawn at
    random (shuffle)."""
    if isinstance(specs, dict):
        if shuffle:
            raise SystemExit("--shuffle needs a list of policies, not an agents file")
        if set(specs) != set(operators):
            raise SystemExit(f"the agents file describes {sorted(specs)}, the operators are {operators}")
        return {op: specs[op] for op in operators}
    if shuffle:
        rng = random.Random(seed)
        return {op: rng.choice(specs) for op in operators}
    if len(specs) == 1:
        specs = specs * len(operators)
    if len(specs) != len(operators):
        raise SystemExit(f"{len(specs)} policies for {len(operators)} operators "
                         f"({', '.join(operators)}); give 1 or {len(operators)}, or use --shuffle")
    return dict(zip(operators, specs))


# ----------------------------------------------------- command-line options

def add_game_arguments(parser):
    """Options of the game itself, identical on the testbed and off-line."""
    parser.add_argument("--payoff", default="utilization", choices=("utilization", "service"))
    parser.add_argument("--value", type=float, default=1.0, help="service payoff: request served on time")
    parser.add_argument("--cost", type=float, default=0.3, help="service payoff: hosting one request")
    parser.add_argument("--price", type=float, default=0.0, help="service payoff: paid to the hosting peer")
    parser.add_argument("--rule", default="lowest_delay", choices=("lowest_delay", "origin_first"))
    parser.add_argument("--max-pool", type=int, help="requests open to bids per epoch (default: all)")
    parser.add_argument("--epoch-ms", type=int, help="time between two decisions (default: YAML)")


def add_agent_arguments(parser, default=None):
    parser.add_argument("--agents", default=default,
                        help="policy of all the operators, one per operator separated by commas "
                             "(e.g. llm,reciprocal), or a YAML file")
    parser.add_argument("--shuffle", action="store_true",
                        help="draw the policy of each operator at every episode")
    parser.add_argument("--out", default="agents_data", help="folder of the recorded data")


def make_env(args, cluster=None) -> FederationEnv:
    payoff = (UtilizationPayoff() if args.payoff == "utilization"
              else ServicePayoff(args.value, args.cost, args.price))
    return FederationEnv(payoff, rule=args.rule, max_pool=args.max_pool, cluster=cluster)
