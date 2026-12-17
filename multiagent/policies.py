"""Built-in operator policies. A policy is any callable(observation) -> Action."""
from __future__ import annotations

import random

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


def make_policy(spec: str, operator=None, seed=0):
    """Build a policy from "name" or "name:parameter", e.g. "selfish:0.75" or "llm".

    `operator` (a scenario.Operator) provides the default selfish ratio of the YAML file.
    """
    name, _, arg = spec.partition(":")
    if name == "cooperative":
        return Cooperative()
    if name == "selfish":
        if not arg and operator is None:
            raise ValueError("selfish needs a ratio, e.g. selfish:0.75")
        return Selfish(float(arg) if arg else operator.selfish_ratio)
    if name == "local_only":
        return LocalOnly()
    if name == "underbid":
        return Underbid(float(arg or 0.5))
    if name == "reciprocal":
        return Reciprocal(int(arg or 2))
    if name == "random":
        return Random(float(arg or 0.5), seed)
    if name == "llm":
        from .llm import LLMPolicy, http_backend
        return LLMPolicy(http_backend(model=arg or None))
    raise ValueError(f"unknown policy: {spec}")
