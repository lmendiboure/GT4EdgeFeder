"""Let a language model play an operator.

LLMPolicy only needs a function prompt -> text, so any model or agent framework can be
plugged in. http_backend covers the servers exposing the OpenAI chat-completions API.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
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
    flagged, so that these epochs can be filtered out of the data.

    memory: number of its own past decisions, with their reasons and results, that the model
    is reminded of."""

    def __init__(self, complete, objective=None, memory=5):
        self.complete, self.objective, self.memory = complete, objective, memory
        self.last, self.history = None, []

    def prompt(self, obs):
        names = list(obs["hosted_for"])
        objective = self.objective or OBJECTIVES["utilization"]
        rules = RULES.format(operator=obs["operator"], n=len(names), names=", ".join(names),
                             objective=objective)
        past = ""
        if self.history:
            past = ("\n\nYour last decisions, oldest first (payoff: received until the next "
                    f"epoch):\n{_compact(self.history)}")
        return f"{rules}{past}\n\nObservation:\n{_compact(obs)}"

    def __call__(self, obs):
        self._add_result(obs.get("my_last_action"))
        prompt = self.prompt(obs)
        answer = self.complete(prompt)
        self.last = {"prompt": prompt, "answer": answer, "reason": None, "error": None}
        try:
            action, self.last["reason"] = parse_answer(answer, obs)
        except (ValueError, TypeError, KeyError, AttributeError) as e:
            self.last["error"] = f"{type(e).__name__}: {e}"
            action = Action()
        self._remember(obs, action)
        return action

    def _remember(self, obs, action):
        if not self.memory:
            return
        bids = len(obs["pool"]) if action.bids is None else len(action.bids)
        self.history.append({"epoch": obs["epoch"], "reason": self.last["reason"], "bids": bids,
                             "local_share": action.local_share,
                             "federated_share": action.federated_share})
        self.history = self.history[-self.memory:]

    def _add_result(self, played):
        """Complete the last decision with what the game made of it."""
        if not self.history or not played:
            return
        decision = self.history[-1]
        if played["epoch"] == decision["epoch"] and played["bids"] == decision["bids"]:
            decision.update(won=len(played["won"]), payoff=played["payoff"])
        else:
            decision["ignored"] = "your answer came too late"


def _compact(data):
    return json.dumps(data, separators=(",", ":"))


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


def make_llm(model=None, url=None, key_env=None, temperature=0.0, timeout=120, retries=4,
             objective=None, memory=5):
    """The `llm` policy, with the options accepted in an agents file."""
    return LLMPolicy(http_backend(model, url, key_env, temperature, timeout, retries), objective, memory)


def http_backend(model=None, url=None, key_env=None, temperature=0.0, timeout=120, retries=4):
    """OpenAI-compatible endpoint.

    model, url : default to the variables LLM_MODEL and LLM_BASE_URL
    key_env    : name of the environment variable holding the API key. Defaults to LLM_API_KEY
                 with LLM_BASE_URL, and to no key with another url, so as not to send it there.
    temperature: None to leave it to the server (some models refuse the parameter)
    retries    : new attempts after a rate limit, a server error or a lost connection
    """
    model = model or os.environ.get("LLM_MODEL")
    if url is None:
        url, key_env = os.environ.get("LLM_BASE_URL"), key_env or "LLM_API_KEY"
        key = os.environ.get(key_env)
    else:
        if key_env and key_env not in os.environ:
            raise ValueError(f"the environment variable {key_env} is not set")
        key = os.environ[key_env] if key_env else None
    if not model or not url:
        raise ValueError("set LLM_BASE_URL (e.g. http://localhost:8000/v1) and LLM_MODEL")

    def complete(prompt):
        body = {"model": model, "messages": [{"role": "user", "content": prompt}]}
        if temperature is not None:
            body["temperature"] = temperature
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(f"{url.rstrip('/')}/chat/completions",
                                         json.dumps(body).encode(), headers)
        for attempt in range(retries + 1):
            pause = 2 ** attempt
            try:
                with urllib.request.urlopen(request, timeout=timeout) as response:
                    return json.load(response)["choices"][0]["message"]["content"]
            except urllib.error.HTTPError as e:
                error = f"HTTP {e.code}: {e.read(500).decode(errors='replace')}"
                if e.code != 429 and e.code < 500:
                    raise RuntimeError(f"{model} at {url}: {error}") from None
                after = e.headers.get("Retry-After", "")
                pause = int(after) if after.isdigit() else pause
            except OSError as e:        # connection refused or lost, timeout
                error = str(e)
            if attempt < retries:
                time.sleep(pause)
        raise RuntimeError(f"{model} at {url}: {error} ({retries + 1} attempts)")
    return complete
