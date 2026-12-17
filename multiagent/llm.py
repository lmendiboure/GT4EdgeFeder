"""Let a language model play an operator.

LLMPolicy only needs a function prompt -> text, so any model or agent framework can be
plugged in. http_backend covers the servers exposing the OpenAI chat-completions API.
"""
from __future__ import annotations

import json
import os
import urllib.request

from .env import Action

RULES = """You are the orchestrator of {operator}, one of {n} operators ({names}) sharing \
their edge servers in a federation.
Every epoch, the operators simultaneously bid on a common pool of waiting requests. A bid \
is the delay you announce for a request. For each request, the operator with the lowest \
announced delay that still has room hosts it, and the request then uses its resources \
until it completes. A request nobody hosts waits for the next epoch, and is eventually lost.
You may skip requests, cap the capacity you open, or announce a delay that differs from \
your real one ("my_delay_ms").

Your objective: {objective}

Answer with a single JSON object:
{{"reason": "<one or two sentences>",
 "bids": "truthful" or {{"<request id>": <announced delay in ms>, ...}},
 "skip": ["<request id>", ...],
 "local_share": <0 to 1, share of your capacity your own requests may fill>,
 "federated_share": <0 to 1, share of your capacity the requests of others may fill>}}
"truthful" bids your real delay on every request not listed in "skip"."""

OBJECTIVES = {
    "utilization": "maximize the average utilization of your own servers over the episode.",
    "service": "maximize your total payoff. You earn {value} for each request of YOUR customers "
               "served on time (by any operator), you pay {cost} for each request you host, and "
               "the origin operator pays {price} to the peer hosting its request.",
}


def objective_for(payoff) -> str:
    """Plain-language version of a built-in payoff."""
    return OBJECTIVES[payoff.name].format(**getattr(payoff, "__dict__", {}))


class LLMPolicy:
    """complete: function (prompt) -> text. After each call, `last` holds the prompt, the raw
    answer and the parsing error, if any. An unusable answer is played as a truthful bid and
    flagged, so that these epochs can be filtered out of the data."""

    def __init__(self, complete, objective=None):
        self.complete, self.objective, self.last = complete, objective, None

    def prompt(self, obs):
        names = list(obs["hosted_for"])
        objective = self.objective or OBJECTIVES["utilization"]
        rules = RULES.format(operator=obs["operator"], n=len(names), names=", ".join(names),
                             objective=objective)
        return f"{rules}\n\nObservation:\n{json.dumps(obs, separators=(',', ':'))}"

    def __call__(self, obs):
        prompt = self.prompt(obs)
        answer = self.complete(prompt)
        self.last = {"prompt": prompt, "answer": answer, "reason": None, "error": None}
        try:
            action, self.last["reason"] = parse_answer(answer, obs)
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            self.last["error"] = f"{type(e).__name__}: {e}"
            action = Action()
        return action


def parse_answer(text, obs):
    """Extract (Action, reason) from a model answer; raises ValueError if it is unusable."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object in the answer")
    data = json.loads(text[start:end + 1])
    delays = {r["id"]: r["my_delay_ms"] for r in obs["pool"]}
    bids = data.get("bids", "truthful")
    if bids == "truthful":
        bids = delays
    else:
        unknown = set(bids) - set(delays)
        if unknown:
            raise ValueError(f"bids on unknown requests: {sorted(unknown)}")
    skip = set(data.get("skip") or [])
    bids = {k: float(v) for k, v in bids.items() if k not in skip}
    if not all(0 <= v < float("inf") for v in bids.values()):
        raise ValueError("announced delays must be finite and positive")
    shares = [float(data.get(k, 1.0)) for k in ("local_share", "federated_share")]
    if not all(0 <= s <= 1 for s in shares):
        raise ValueError(f"shares outside [0, 1]: {shares}")
    return Action(bids, *shares), data.get("reason")


def http_backend(model=None, url=None, key=None, temperature=0.0, timeout=120):
    """OpenAI-compatible endpoint. Defaults: LLM_MODEL, LLM_BASE_URL, LLM_API_KEY."""
    model = model or os.environ.get("LLM_MODEL")
    url = url or os.environ.get("LLM_BASE_URL")
    key = key or os.environ.get("LLM_API_KEY")
    if not model or not url:
        raise ValueError("set LLM_BASE_URL (e.g. http://localhost:8000/v1) and LLM_MODEL")

    def complete(prompt):
        body = {"model": model, "temperature": temperature,
                "messages": [{"role": "user", "content": prompt}]}
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(f"{url.rstrip('/')}/chat/completions",
                                         json.dumps(body).encode(), headers)
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)["choices"][0]["message"]["content"]
    return complete
