"""The federation as a repeated multi-agent game.

One player per operator. At every epoch each player sees the shared pool of
waiting requests and its own resources, then submits an Action. The requests
are allocated with the FairMEC rule (lowest announced delay wins) and each
player receives a payoff. The requests run on a cluster: the Minikube testbed
(KubernetesCluster) or its off-line stand-in (SimulatedCluster).
"""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Dict, Optional

from .cluster import SimulatedCluster
from .scenario import QOS_PRIORITY, RESOURCES, Scenario

# Threshold used by plots/satisfaction_rate_plot.py
SATISFACTION_MS = 40_000


@dataclass
class Action:
    """What an operator decides for one epoch.

    bids            : {request id: announced delay in ms}. A missing id means "I do not
                      want this request". None means a truthful bid on every request.
                      Announcing a delay different from the real one is allowed.
    local_share     : fraction of its capacity the operator lets its own requests fill
    federated_share : fraction of its capacity the requests of its peers may fill
    """
    bids: Optional[Dict[str, float]] = None
    local_share: float = 1.0
    federated_share: float = 1.0


@dataclass
class Outcome:
    """What happened to a request."""
    request: object
    status: str                          # running, then served or failed; or expired
    decided_ms: int
    host: Optional[str] = None           # None if it expired
    announced_ms: Optional[float] = None
    finish_ms: Optional[int] = None
    e2e_ms: Optional[int] = None
    on_time: bool = False


class UtilizationPayoff:
    """Payoff of the paper: the operator's own mean CPU/RAM/storage utilization, integrated
    over time (1 = fully used during one nominal epoch)."""
    name = "utilization"

    def __call__(self, env, launched, finished):
        return dict(env.work)


@dataclass
class ServicePayoff:
    """Not in the paper: an economic payoff under which cooperating is not free.

    An operator earns `value` for each of its OWN requests served on time, wherever it
    runs, pays `cost` for each request it hosts, and pays `price` to the peer that hosts
    one of its requests. Cost and price are settled at launch, value at completion. price < cost gives a public-good game (everybody wants the others
    to host), price > cost gives a market. The defaults are placeholders to calibrate.
    """
    value: float = 1.0
    cost: float = 0.3
    price: float = 0.0
    name = "service"

    def __call__(self, env, launched, finished):
        pay = dict.fromkeys(env.scenario.operators, 0.0)
        for o in finished:
            pay[o.request.origin] += self.value * o.on_time
        for o in launched:
            pay[o.host] -= self.cost
            if o.host != o.request.origin:
                pay[o.request.origin] -= self.price
                pay[o.host] += self.price
        return pay


class FederationEnv:
    """reset(scenario) -> observations; step(actions) -> observations, payoffs, done, info

    cluster : where the requests run (default: SimulatedCluster)
    rule  : "lowest_delay" (FairMEC) or "origin_first" (the origin operator has priority on
            its own requests, as in multi_parameter_partial_selfish_node_selector)
    order : order in which waiting requests are allocated: "priority" (G, B, BE, as in the
            paper) or "arrival"
    max_pool : open only the first max_pool waiting requests to bids at each epoch (default:
            all). Keeps observations, hence LLM prompts, short when the federation is loaded.
    """

    def __init__(self, payoff=None, rule="lowest_delay", order="priority",
                 satisfaction_ms=SATISFACTION_MS, max_pool=None, cluster=None):
        if rule not in ("lowest_delay", "origin_first"):
            raise ValueError(f"unknown rule: {rule}")
        if order not in ("priority", "arrival"):
            raise ValueError(f"unknown order: {order}")
        if max_pool is not None and max_pool < 1:
            raise ValueError("max_pool must be at least 1")
        self.payoff, self.max_pool = payoff or UtilizationPayoff(), max_pool
        self.rule, self.order, self.satisfaction_ms = rule, order, satisfaction_ms
        self.cluster = cluster or SimulatedCluster()

    # ------------------------------------------------------------------ episode

    def reset(self, scenario: Scenario):
        self.scenario = scenario
        self.agents = list(scenario.operators)
        self.epoch, self.now = 0, 0
        self.used = {op: [0.0] * len(RESOURCES) for op in self.agents}
        self.work = dict.fromkeys(self.agents, 0.0)     # utilization x time since the last step
        self.running, self.pool, self.outcomes = {}, [], []
        self.last_round, self._last_actions = [], {}
        self.totals = dict.fromkeys(self.agents, 0.0)
        # hosted[a][b]: requests of b's customers that a has hosted (public, winners are known)
        self.hosted = {a: dict.fromkeys(self.agents, 0) for a in self.agents}
        self._next = 0
        self._rank = {r.id: i for i, r in enumerate(scenario.requests)}
        self._epoch_start = 0
        self.cluster.start(scenario)
        while not self.pool and self._next < len(scenario.requests):
            self._advance()
        self.work = dict.fromkeys(self.agents, 0.0)
        return self.observe()

    def step(self, actions: Dict[str, Action]):
        if set(actions) != set(self.agents):
            raise ValueError(f"one action per operator expected, got {sorted(actions)}")
        actions = {op: self._check(op, a) for op, a in actions.items()}
        decision_epoch = self.epoch
        visible, hidden = self.visible(), self.pool[len(self.visible()):]
        finished = self._elapse(self.cluster.now())     # time may have passed while agents decided
        new, waiting = [], []
        for request in visible:
            host = self._allocate(request, actions)
            if host is None:
                waiting.append(request)
            else:
                new.append(self._start(request, host, actions[host].bids[request.id]))
        self.pool = self._sorted(waiting + hidden)
        self.last_round = [{"request": o.request.id, "origin": o.request.origin, "winner": o.host,
                            "announced_ms": o.announced_ms} for o in new]
        info = {"actions": actions, "allocated": new, "finished": finished, "expired": [],
                "utilization": {op: self.utilization(op) for op in self.agents}}

        while True:     # next epoch with a decision to take, or end of the last request
            done_now, expired = self._advance()
            finished += done_now
            info["expired"] += expired
            done = not (self.pool or self.running or self._next < len(self.scenario.requests))
            if self.pool or done:
                break
        payoffs = self.payoff(self, new, finished)
        for op, p in payoffs.items():
            self.totals[op] += p
            self._last_actions[op] = {"epoch": decision_epoch, "bids": len(actions[op].bids),
                                      "won": [o.request.id for o in new if o.host == op],
                                      "payoff": round(p, 6)}
        self.work = dict.fromkeys(self.agents, 0.0)
        return self.observe(), payoffs, done, info

    # -------------------------------------------------------------- observations

    def visible(self):
        return self.pool[:self.max_pool]

    def observe(self):
        """Each operator only sees the pool, its own resources and public history."""
        return {op: self._observe(op) for op in self.agents}

    def _observe(self, op):
        operator = self.scenario.operators[op]
        return {
            "operator": op,
            "epoch": self.epoch,
            "time_ms": self.now,
            "resources": {name: {"used": round(u, 4), "capacity": round(c, 4)}
                          for name, u, c in zip(RESOURCES, self.used[op], operator.capacity)},
            "pool": [{
                "id": r.id, "app": r.app, "qos": r.qos, "origin": r.origin,
                "waited_ms": self.now - r.arrival_ms,
                "demand": dict(zip(RESOURCES, r.demand)),
                "my_delay_ms": self.scenario.service_ms(r, op),
                "fits": self.fits(op, r, 1.0),
            } for r in self.visible()],
            "waiting_total": len(self.pool),
            "last_round": list(self.last_round),
            "hosted_for": {a: dict(row) for a, row in self.hosted.items()},
            "my_last_action": self._last_actions.get(op),
            "my_total_payoff": round(self.totals[op], 6),
        }

    def utilization(self, op):
        return dict(zip(RESOURCES, (u / c for u, c in
                                    zip(self.used[op], self.scenario.operators[op].capacity))))

    # ---------------------------------------------------------------- mechanics

    def fits(self, op, request, share):
        # Strict inequality, as in functions/nodes_manager.py
        return all(u + d < share * c for u, d, c in
                   zip(self.used[op], request.demand, self.scenario.operators[op].capacity))

    def _check(self, op, action) -> Action:
        bids = action.bids
        if bids is None:
            bids = {r.id: self.scenario.service_ms(r, op) for r in self.visible()}
        else:
            known = {r.id for r in self.visible()}
            bad = {k: v for k, v in bids.items()
                   if k not in known or not math.isfinite(v) or v < 0}
            if bad:
                raise ValueError(f"{op}: invalid bids {bad}")
        for share in (action.local_share, action.federated_share):
            if not 0 <= share <= 1:
                raise ValueError(f"{op}: shares must be in [0, 1], got {share}")
        return Action(dict(bids), action.local_share, action.federated_share)

    def _allocate(self, request, actions):
        """Lowest announced delay among the bidders that still have room."""
        bidders = []
        for op, action in actions.items():
            if request.id in action.bids:
                own = op == request.origin
                first = self.rule == "origin_first" and own
                bidders.append((not first, action.bids[request.id], _tie_break(op, request.id), op,
                                action.local_share if own else action.federated_share))
        for _, _, _, op, share in sorted(bidders):
            if self.fits(op, request, share):
                return op
        return None

    def _start(self, request, host, announced):
        decided = self.cluster.now()
        self.cluster.launch(request, host, waiting=len(self.pool))
        for k, d in enumerate(request.demand):
            self.used[host][k] += d
        outcome = Outcome(request, "running", decided, host, announced)
        self.running[request.id] = outcome
        self.outcomes.append(outcome)
        self.hosted[host][request.origin] += 1
        return outcome

    def _elapse(self, now):
        """Move the clock, release the resources of the requests that finished meanwhile."""
        for op in self.agents:
            load = sum(self.utilization(op).values()) / len(RESOURCES)
            self.work[op] += load * (now - self.now) / self.scenario.epoch_ms
        self.now = now
        finished = []
        for request_id, finish, success in self.cluster.finished():
            o = self.running.pop(request_id)
            o.status, o.finish_ms = "served" if success else "failed", finish
            if success:     # the network is not emulated: add its delays to the measured time
                o.e2e_ms = (o.request.ran_delay_ms + self.scenario.transfer_ms(o.request, o.host)
                            + finish - o.request.arrival_ms)
                o.on_time = o.e2e_ms < self.satisfaction_ms
            for k, d in enumerate(o.request.demand):
                self.used[o.host][k] -= d
            finished.append(o)
        for op in {o.host for o in finished}:   # no floating-point residue on an idle operator
            if not any(o.host == op for o in self.running.values()):
                self.used[op] = [0.0] * len(RESOURCES)
        return finished

    def _advance(self):
        """Go to the next epoch: completions, expirations, arrivals. An epoch lasts epoch_ms,
        or longer on a real cluster if the agents took more time than that."""
        self.epoch += 1
        self._epoch_start = self.cluster.wait(self._epoch_start + self.scenario.epoch_ms)
        finished = self._elapse(self._epoch_start)

        expired = [r for r in self.pool if self._hopeless(r)]
        for r in expired:
            self.outcomes.append(Outcome(r, "expired", self.now))
        gone = {r.id for r in expired}
        self.pool = [r for r in self.pool if r.id not in gone]

        requests = self.scenario.requests
        while self._next < len(requests) and requests[self._next].arrival_ms <= self.now:
            self.pool.append(requests[self._next])
            self._next += 1
        self.pool = self._sorted(self.pool)
        return finished, [r.id for r in expired]

    def _sorted(self, pool):
        if self.order == "priority":
            return sorted(pool, key=lambda r: (QOS_PRIORITY[r.qos], r.arrival_ms, self._rank[r.id]))
        return sorted(pool, key=lambda r: (r.arrival_ms, self._rank[r.id]))

    def _hopeless(self, r):
        fastest = min(self.scenario.service_ms(r, op) for op in self.agents)
        return r.ran_delay_ms + self.now - r.arrival_ms + fastest >= self.satisfaction_ms

    # ------------------------------------------------------------------ results

    def summary(self):
        """Federation metrics and one row of metrics per operator."""
        served = [o for o in self.outcomes if o.status == "served"]
        rows = {}
        for op in self.agents:
            mine = [o for o in self.outcomes if o.request.origin == op]
            mine_served = [o for o in mine if o.status == "served"]
            rows[op] = {
                "payoff": self.totals[op],
                "requests": len(mine),
                "satisfaction": _ratio(sum(o.on_time for o in mine), len(mine)),
                "mean_e2e_ms": _ratio(sum(o.e2e_ms for o in mine_served), len(mine_served)),
                "hosted_own": self.hosted[op][op],
                "hosted_for_others": sum(self.hosted[op].values()) - self.hosted[op][op],
                "offloaded": sum(o.host != op for o in mine_served),
                "expired": sum(o.status == "expired" for o in mine),
                "failed": sum(o.status == "failed" for o in mine),
            }
        federation = {
            "welfare": sum(self.totals.values()),
            "requests": len(self.outcomes),
            "satisfaction": _ratio(sum(o.on_time for o in self.outcomes), len(self.outcomes)),
            "mean_e2e_ms": _ratio(sum(o.e2e_ms for o in served), len(served)),
            "mean_wait_ms": _ratio(sum(o.decided_ms - o.request.arrival_ms for o in served), len(served)),
            "offloaded_ratio": _ratio(sum(o.host != o.request.origin for o in served), len(served)),
            "expired": sum(o.status == "expired" for o in self.outcomes),
            "failed": sum(o.status == "failed" for o in self.outcomes),
            "jain_satisfaction": _jain([r["satisfaction"] for r in rows.values() if r["requests"]]),
        }
        return federation, rows


def _tie_break(op, request_id):
    return hashlib.sha256(f"{op}|{request_id}".encode()).hexdigest()


def _ratio(a, b):
    return a / b if b else None


def _jain(x):
    total = sum(v * v for v in x)
    return sum(x) ** 2 / (len(x) * total) if total else None

