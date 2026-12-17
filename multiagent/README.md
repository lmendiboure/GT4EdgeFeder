# Agents on the FairMEC testbed

Each operator of the federation can be driven by an agent: a fixed rule, an RL policy or an LLM.
The agents bid, and every request they win becomes a real pod on the node of that operator.

Requires Python 3.9+ and `scripts/requirements.txt`.

## Running on Minikube

```bash
cd scripts && ./start-minikube.sh 4 && cd ..                        # cluster + config/temp-config.yaml
cd data && python3 pods_dataset_generator.py uniform && cd ..       # workload

python3 main.py 1 --agents cooperative                              # FairMEC on every operator
python3 main.py 3 --agents cooperative,selfish:0.75,reciprocal,local_only    # one policy per operator
python3 main.py 1 --solution selfish                                # centralized solutions, without agents
```

With `--agents`, `main.py` does what it always did (clean-up, warm-up, results in `plots/results`,
usable by the plotting scripts) and also writes the data of the agents in `--out` (default
`agents_data/`). All experiments replay the pods dataset; `--seed` draws a new workload for each.

Time keeps running while the agents think: requests arrive, pods complete. The operators decide
in parallel and, as in the protocol of the paper, the bids of an operator that does not answer in
time are ignored (`--decision-timeout`, 30 s by default).

### Calibrating the delays

Operators bid with the `average-processing-delay` of the YAML, which depends on the machine. Measure
them once on yours, then use the corrected configuration:

```bash
python3 main.py 1 --agents cooperative --out data_coop
python3 -m multiagent.calibrate data_coop --out config/config-4-calibrated.yaml
cp config/config-4-calibrated.yaml config/temp-config.yaml      # or ./start-minikube.sh 4-calibrated
```

One factor per application and class is applied to all the operators, which keeps the differences
between them. `--per-operator` measures each node separately, with fewer samples for each delay.

## Preparing agents off-line

An experiment takes a minute or more on the testbed. `multiagent.generate` plays the same game, with the
same agents, options and output files, on a simulated cluster: use it to debug an agent, train an
RL policy or compute a payoff matrix, then run `main.py` for the measurements.

```bash
python3 -m multiagent.generate --config config-4 --episodes 200 --shuffle \
    --agents cooperative,selfish,reciprocal,underbid:0.5

# payoff matrix, Nash equilibria and welfare optimum
python3 -m multiagent.metagame --config config-2 --mode high --payoff service \
    --strategies cooperative,local_only
```

Two differences: the pods last exactly the `average-processing-delay` of the YAML, and time stops
while the agents decide.

## The game

- **Players**: the operators, one node each as in the testbed (2, 3, 4, 5, 6 or 8 depending on the config).
- **Epoch**: every `game_interval`, all operators act simultaneously on the pool of waiting requests.
- **Action**: a bid per request, i.e. the delay the operator *announces* (no bid = not interested),
  and two caps on the capacity opened to its own requests and to those of its peers.
- **Allocation**: requests are taken by priority (G, B, BE). The lowest announced delay wins among
  the bidders that still have room. A request nobody hosts waits, and expires once it can no
  longer finish within 40 s, the satisfaction threshold of `plots/satisfaction_rate_plot.py`.
- **Information**: an operator sees the pool, its own resources, and who hosted what so far.
  It never sees the load of its peers. It also gets the result of its own last action.
- **Payoff**, at each epoch:
  - `utilization` (default, the payoff of the paper): own mean CPU/RAM/storage utilization;
  - `service` (**not in the paper**): `value` per own request served on time (settled when its
    pod completes), minus `cost` per request hosted, with `price` paid by the origin operator to the hosting peer. The defaults
    (1, 0.3, 0) are placeholders, to be calibrated.

With `service`, the price sets the type of game. On `config-2 --mode high` with the default cost,
`cooperative` against `local_only` (5 workloads) gives:

| price | pure Nash equilibria | welfare at equilibrium (best: 208.5) |
|---|---|---|
| 0 | nobody hosts for the others | 182.0 |
| 0.3 | three equilibria, cooperation included | 182.0 to 208.5 |
| 0.6 | full cooperation | 208.5 |

## Plugging in an agent

A policy is any function from an observation (a JSON-serializable dict) to an `Action`.

```python
from multiagent import Action, FederationEnv, ServicePayoff, load_scenario, play
from multiagent.policies import Cooperative

def my_agent(obs):
    """Refuse best-effort requests coming from the others."""
    return Action(bids={r["id"]: r["my_delay_ms"] for r in obs["pool"]
                        if r["origin"] == obs["operator"] or r["qos"] != "besteffort"})

scenario = load_scenario("config-4", seed=0, mode="high")
policies = {op: Cooperative() for op in scenario.operators}
policies["minikube"] = my_agent
federation, operators = play(FederationEnv(ServicePayoff(price=0.2)), scenario, policies)
```

On the testbed, the same code with `FederationEnv(..., cluster=KubernetesCluster(config))`, where
`config` is the content of `temp-config.yaml`.

`main.py` and `generate` load an agent from any Python file with `module:name`, a function or a
class: `--agents my_agents:my_agent,cooperative,cooperative,cooperative`. If it sets `self.last` to a
dict at each call, that dict is recorded with the decision, in the `llm` field.

To give options to the agents, use a YAML file, `--agents agents.yaml`, with one entry per operator:

```yaml
minikube:     {policy: llm, model: model-a, url: "http://localhost:8000/v1"}
minikube-m02: {policy: llm, model: model-b, url: "https://provider.example/v1", key_env: PROVIDER_KEY,
               memory: 10, temperature: null, objective: "maximize the satisfaction of all the customers."}
minikube-m03: {policy: "my_agents:MyAgent", any_option: 3}
minikube-m04: reciprocal
```

For RL, use `env.reset(scenario)` and `env.step({operator: Action})`, which returns
`observations, payoffs, done, info`.

Built-in policies: `cooperative` (FairMEC), `selfish[:ratio]` (competitor of the paper, ratio of
the YAML by default), `local_only` (free rider), `reciprocal[:margin]` (tit-for-tat),
`underbid[:factor]` (lies about its delay), `random[:p]`, `llm[:model]`.

## LLM agents

`llm` calls any server exposing the OpenAI chat-completions API (vLLM, Ollama, a provider...):

```bash
export LLM_BASE_URL=http://localhost:8000/v1 LLM_MODEL=my-model   # and LLM_API_KEY if needed
python3 main.py 1 --agents llm,reciprocal,reciprocal,reciprocal \
    --payoff service --max-pool 15 --epoch-ms 2000 --out data_llm
```

Keep `--max-pool` and `--epoch-ms` for LLMs: on `config-4` they cut the average prompt from about
15,500 to 5,400 characters and the calls per episode from about 385 to 105 if all operators are LLMs.

Options of `llm` in an agents file: `model`, `url`, `key_env` (name of the variable holding the key:
never write a key in the file), `temperature` (`null` if the model refuses it), `timeout`, `retries`
(after a rate limit or a server error), `objective` (replaces the one derived from `--payoff`) and
`memory` (number of its own past decisions, with their results, the model is reminded of; 5 by
default, 0 for none). The operators cannot send messages to each other.

To use another client or an agent framework, pass your own function: `LLMPolicy(complete=prompt_to_text)`.
An answer that cannot be parsed is played as a truthful bid and flagged in `llm.error`, an answer
that comes too late counts as no bid and is flagged in `missed`: **filter these rows** before analysing the behaviour of a model.

## Data recorded

| file | one row per | content |
|---|---|---|
| `decisions.jsonl.gz` | operator and epoch | observation, action, requests won, payoff, decision time; for LLMs: prompt, raw answer, stated reason, parsing error |
| `requests.csv` | request | origin, host, announced, predicted and actual delay, end-to-end delay, on time or not |
| `operators.csv` | operator and episode | policy, payoff, satisfaction, hosted for itself / for others, expired, failed |
| `episodes.csv` | episode | welfare, satisfaction, mean delays, offloading ratio, Jain index |
| `run.json` | run | all the settings |

`pandas.read_json("decisions.jsonl.gz", lines=True)` reads the first one. Off-line, two
runs with the same options give the same data (LLMs aside).

`e2e_ms` is the RAN delay + the transfer between operators + the time measured from arrival to
completion: the network is not emulated by the pods. In `plots/results`, `e2eDelay` is the measured
part only, `queuing_delay` the time from arrival to launch, and `waiting_number` the number of
requests open to bids at that time.

`metagame` writes the payoff of each strategy profile, the pure Nash equilibria, the welfare
optimum, and two gaps: `exact_potential_gap` (0 if the game has an exact potential) and
`welfare_potential_gap` (0 if that potential is the total payoff). The number of simulated
profiles is strategies^operators.

## Tests and limits

`python3 -m pytest tests` needs no cluster: `tests/fake_kubernetes` stands in for the Kubernetes
API and `main.py` runs against it from start to end. The tests also check that, given the same
state, the agents place requests like `multi_parameter_cooperative_node_selector` and
`multi_parameter_partial_selfish_node_selector` (the latter with `--rule origin_first`, where the
origin operator has priority on its requests).

- An operator bids the `average-processing-delay` of the YAML, not a live estimate. `requests.csv`
  gives both (`predicted_ms`, `actual_ms`).
- An operator fully controls what it hosts, not where its own requests go: a peer that announces
  a lower delay takes them. It can keep them by announcing less, or with `--rule origin_first`.
- A request that can no longer finish within 40 s expires. The centralized solutions never drop one.
- The centralized solutions remove requests from the list they iterate on, so the request following
  each placement waits one more epoch, and their sort by priority is not used. The agents examine
  every request at each epoch, in priority order.
- `deadline` in the YAML files is not used.
- In `config-5`, `selfish` at 0.5 cannot host anything: half the RAM of a node is less than any
  request needs.

Same license as the repository: CC BY-NC-SA 4.0.
