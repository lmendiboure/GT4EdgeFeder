"""LLM agents, agents files, external agents and calibration."""
import gzip
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from multiagent import Action, FederationEnv, calibrate, generate, load_scenario  # noqa: E402
from multiagent.llm import LLMPolicy, http_backend  # noqa: E402
from multiagent.policies import make_policy  # noqa: E402
from multiagent.scenario import load_config  # noqa: E402

TRUTHFUL = '{"reason": "because", "bids": "truthful"}'


@pytest.fixture
def llm_server(monkeypatch):
    """Starts servers answering with the given HTTP codes, then 200; records the requests."""
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    for name in ("LLM_MODEL", "LLM_BASE_URL", "LLM_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    servers = []

    def start(*codes):
        codes, received = list(codes), []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append({**body, "key": self.headers["Authorization"]})
                code = codes.pop(0) if codes else 200
                self.send_response(code)
                self.end_headers()
                self.wfile.write(b"quota exceeded" if code != 200 else json.dumps(
                    {"choices": [{"message": {"content": TRUTHFUL}}]}).encode())

            def log_message(self, *a):
                pass
        servers.append(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        threading.Thread(target=servers[-1].serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{servers[-1].server_port}/v1", received
    yield start
    for server in servers:
        server.shutdown()


@pytest.fixture
def pauses(monkeypatch):
    waited = []
    monkeypatch.setattr("multiagent.llm.time.sleep", waited.append)
    return waited


def test_temporary_llm_errors_are_retried(llm_server, pauses):
    url, received = llm_server(429, 503)
    assert http_backend("m", url)("hello") == TRUTHFUL
    assert len(received) == 3 and pauses == [1, 2]


def test_permanent_llm_errors_are_explicit(llm_server, pauses):
    url, received = llm_server(401)
    with pytest.raises(RuntimeError, match="HTTP 401: quota exceeded"):
        http_backend("m", url)("hello")
    assert len(received) == 1 and not pauses
    url, received = llm_server(*[503] * 10)
    with pytest.raises(RuntimeError, match="3 attempts"):
        http_backend("m", url, retries=2)("hello")
    with pytest.raises(RuntimeError, match="2 attempts"):
        http_backend("m", "http://127.0.0.1:9/v1", retries=1)("hello")


def test_api_key_only_goes_to_its_server(llm_server, monkeypatch):
    default, at_default = llm_server()
    other, at_other = llm_server()
    monkeypatch.setenv("LLM_BASE_URL", default)
    monkeypatch.setenv("LLM_API_KEY", "secret")
    monkeypatch.setenv("OTHER_KEY", "other")
    http_backend("m")("x")
    http_backend("m", other)("x")
    http_backend("m", other, key_env="OTHER_KEY", temperature=None)("x")
    assert at_default[0]["key"] == "Bearer secret"
    assert [r["key"] for r in at_other] == [None, "Bearer other"]
    assert [r.get("temperature") for r in at_other] == [0.0, None]
    with pytest.raises(ValueError, match="MISSING_KEY"):
        http_backend("m", other, key_env="MISSING_KEY")


def test_agents_file_with_several_servers_and_an_external_agent(llm_server, tmp_path, monkeypatch):
    (first, at_first), (second, at_second) = llm_server(), llm_server()
    (tmp_path / "my_agents.py").write_text(
        "from multiagent import Action\n"
        "class Picky:\n"
        "    def __init__(self, qos): self.qos = qos\n"
        "    def __call__(self, obs):\n"
        "        self.last = {'note': 'mine'}\n"
        "        return Action({r['id']: r['my_delay_ms'] for r in obs['pool'] if r['qos'] == self.qos})\n")
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.setenv("SECRET_KEY", "do-not-write-me")
    agents = {"minikube": {"policy": "llm", "model": "a", "url": first, "key_env": "SECRET_KEY",
                           "memory": 2, "objective": "help the others."},
              "minikube-m02": {"policy": "llm", "model": "b", "url": second, "name": "rival"},
              "minikube-m03": {"policy": "my_agents:Picky", "qos": "guaranteed"},
              "minikube-m04": "reciprocal"}
    (tmp_path / "agents.yaml").write_text(yaml.safe_dump(agents))
    out = tmp_path / "out"
    generate.main(["--config", "config-4", "--agents", str(tmp_path / "agents.yaml"), "--episodes", "1",
                   "--payoff", "service", "--max-pool", "10", "--epoch-ms", "4000", "--out", str(out)])
    assert {r["model"] for r in at_first} == {"a"} and {r["model"] for r in at_second} == {"b"}
    assert "Your objective: help the others." in at_first[0]["messages"][0]["content"]
    assert "you pay 0.3" in at_second[0]["messages"][0]["content"]
    with gzip.open(out / "decisions.jsonl.gz", "rt") as f:
        rows = [json.loads(line) for line in f]
    assert {r["operator"]: r["policy"] for r in rows} == {
        "minikube": "llm:a", "minikube-m02": "rival", "minikube-m03": "my_agents:Picky",
        "minikube-m04": "reciprocal"}
    picky = [r for r in rows if r["operator"] == "minikube-m03"]
    assert picky[0]["llm"] == {"note": "mine"}
    assert all("-gu-" in request for r in picky for request in r["action"]["bids"])
    assert "do-not-write-me" not in (out / "run.json").read_text()


def test_agents_file_must_match_the_operators(tmp_path):
    (tmp_path / "agents.yaml").write_text("minikube: cooperative\n")
    with pytest.raises(SystemExit, match="agents file"):
        generate.main(["--config", "config-2", "--agents", str(tmp_path / "agents.yaml"), "--out", str(tmp_path)])


@pytest.mark.parametrize("spec", ["unknown", "cooperative:3", {"model": "x"}, "selfish"])
def test_wrong_policies_are_refused(spec):
    with pytest.raises(ValueError):
        make_policy(spec)


def test_memory_tells_the_llm_what_became_of_its_decisions():
    prompts = []
    policy = LLMPolicy(lambda p: prompts.append(p) or TRUTHFUL, memory=2)
    env = FederationEnv()
    obs = env.reset(load_scenario("config-2", seed=0))
    assert obs["minikube"]["my_last_action"] is None
    for step in range(5):
        action = policy(obs["minikube"])
        if step == 3:
            action = Action({})         # what the game plays when an answer comes too late
        obs, pay, _, info = env.step({"minikube": action, "minikube-m02": Action()})
        won = sum(o.host == "minikube" for o in info["allocated"])
        assert obs["minikube"]["my_last_action"]["payoff"] == pytest.approx(pay["minikube"], abs=1e-6)
        if step == 2:
            expected = (won, obs["minikube"]["my_last_action"]["payoff"])
    assert "Your last decisions" not in prompts[0]
    history = json.loads(prompts[4].split("next epoch):\n")[1].split("\n\nObservation")[0])
    assert len(history) == 2 and history[0]["reason"] == "because"
    assert (history[0]["won"], history[0]["payoff"]) == expected
    assert history[1]["ignored"] == "your answer came too late" and "payoff" not in history[1]


def test_calibration():
    config = load_config("config-4")
    old = calibrate.delays(config)
    factors = {"aeneas-pod": 1.12, "julius-pod": 0.85, "mrleo-pod": 0.64}
    noise = (0.9, 0.95, 1, 1.05, 1.1)
    measures = [(op, app, qos, old[op, app, qos] * factors[app] * n)
                for op, app, qos in old for n in noise if (app, qos) != ("mrleo-pod", "besteffort")]
    new, used = calibrate.calibrate(config, measures)
    for (op, app, qos), ms in calibrate.delays(new).items():
        factor = 1 if (app, qos) == ("mrleo-pod", "besteffort") else factors[app]
        assert ms == pytest.approx(old[op, app, qos] * factor, abs=1)
    assert calibrate.error(new, measures) < 0.06 < calibrate.error(config, measures)
    assert calibrate.delays(config) == old      # the original is not modified
    slow = [(op, app, qos, ms * (2 if op == "minikube" else 1)) for op, app, qos, ms in measures]
    new, _ = calibrate.calibrate(config, slow, per_operator=True)
    assert calibrate.delays(new)["minikube", "julius-pod", "guaranteed"] == pytest.approx(
        2 * 0.85 * old["minikube", "julius-pod", "guaranteed"], abs=1)
