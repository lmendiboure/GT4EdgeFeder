"""Built-in operator policies. A policy is any callable(observation) -> Action."""
from __future__ import annotations

import importlib
import random
from functools import partial

from .env import Action


class Cooperative:
    """FairMEC: truthful bid on every request, full capacity open to the federation."""

    def __call__(self, obs):
        return Action()


class Selfish:
    """Competitor of the paper: `ratio` of the capacity for local requests, 1 - ratio for peers."""

    def __init__(self, ratio):
        self.ratio = ratio

    def __call__(self, obs):
        return Action(local_share=self.ratio, federated_share=1 - self.ratio)


class LocalOnly:
    """Free rider: never hosts for the others, but still lets them host its requests."""

    def __call__(self, obs):
        return Action(bids=_truthful(obs, lambda r: r["origin"] == obs["operator"]))


class Underbid:
    """Announces `factor` x the real delay (factor < 1 to win more requests)."""

    def __init__(self, factor=0.5):
        self.factor = factor

    def __call__(self, obs):
        return Action(bids={r["id"]: self.factor * r["my_delay_ms"] for r in obs["pool"]})


class Reciprocal:
    """Tit-for-tat: hosts for a peer as long as it is owed at most `margin` requests."""

    def __init__(self, margin=2):
        self.margin = margin

    def __call__(self, obs):
        me, hosted = obs["operator"], obs["hosted_for"]
        credit = {p: hosted[p][me] + self.margin - hosted[me][p] for p in hosted if p != me}
        return Action(bids=_truthful(obs, lambda r: r["origin"] == me or credit[r["origin"]] > 0))


class Random:
    """Bids truthfully on each request with probability p."""

    def __init__(self, p=0.5, seed=0):
        self.p, self.rng = p, random.Random(seed)

    def __call__(self, obs):
        return Action(bids=_truthful(obs, lambda r: self.rng.random() < self.p))


def _truthful(obs, keep):
    return {r["id"]: r["my_delay_ms"] for r in obs["pool"] if keep(r)}


def make_policy(spec, operator=None, seed=0):
    """Build a policy from a text, "name" or "name:parameter" ("selfish:0.75", "llm:my-model"),
    or from a mapping with its options ({"policy": "llm", "model": "my-model", "memory": 10}).

    An agent defined elsewhere is given as "module:Class" or "module:function".
    `operator` (a scenario.Operator) provides the default selfish ratio of the YAML file.
    """
    options = dict(spec) if isinstance(spec, dict) else {"policy": spec}
    if "policy" not in options:
        raise ValueError(f"no policy in {spec}")
    options.pop("name", None)
    name, _, arg = options.pop("policy").partition(":")
    if name == "llm":
        from .llm import make_llm
        if arg:
            options["model"] = arg
        return make_llm(**options)
    if name in BUILT_IN:
        policy, option, kind = BUILT_IN[name]
        if arg:
            if option is None:
                raise ValueError(f"{name} takes no parameter")
            options[option] = kind(arg)
        if name == "selfish" and "ratio" not in options:
            if operator is None:
                raise ValueError("selfish needs a ratio, e.g. selfish:0.75")
            options["ratio"] = operator.selfish_ratio
        if name == "random":
            options.setdefault("seed", seed)
        return policy(**options)
    if not arg:
        raise ValueError(f"unknown policy: {name} (built-in: {', '.join([*BUILT_IN, 'llm'])}; "
                         "for your own agent: module:Class)")
    agent = getattr(importlib.import_module(name), arg)
    return agent(**options) if isinstance(agent, type) else partial(agent, **options)


def policy_name(spec) -> str:
    """Name of a policy in the recorded data."""
    if not isinstance(spec, dict):
        return spec
    return spec.get("name") or ":".join(filter(None, [spec["policy"], spec.get("model")]))


# name: (class, option set by "name:parameter", its type)
BUILT_IN = {
    "cooperative": (Cooperative, None, None),
    "selfish": (Selfish, "ratio", float),
    "local_only": (LocalOnly, None, None),
    "underbid": (Underbid, "factor", float),
    "reciprocal": (Reciprocal, "margin", int),
    "random": (Random, "p", float),
}
