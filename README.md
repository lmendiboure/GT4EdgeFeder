# FAIRMEC repository

Testbed for federations of MEC operators on Minikube: `main.py` runs the solutions of the paper, or one
agent (rule, RL policy, LLM) per operator.

## Getting started

Python 3.9+. No cluster is needed for this part:

```bash
git clone https://github.com/lmendiboure/GT4EdgeFeder.git
cd GT4EdgeFeder
python3 -m venv ../fairmec-venv && source ../fairmec-venv/bin/activate
pip install kubernetes PyYAML pytest

python3 -m pytest tests                                                              # about one minute
python3 -m multiagent.generate --config config-4 --episodes 5 --agents cooperative   # data in agents_data/
```

Everything is on the `main` branch.

**Next: [multiagent/README.md](multiagent/README.md)**, for the rules of the game, how to plug in your own
agent or an LLM, the data recorded, and the experiments on Minikube (which also need Docker, Minikube and
kubectl).

## Contents

| folder | content |
|---|---|
| `main.py` | experiments on Minikube |
| `multiagent/` | the federation as a multi-agent game: agents, off-line simulation, calibration |
| `functions/` | centralized solutions of the paper, management and monitoring of the pods |
| `config/` | one configuration per number of operators (2, 3, 4, 5, 6, 8) |
| `data/` | workload generator and 5G measurements |
| `scripts/` | installation and start of Minikube |
| `plots/` | plotting scripts (they also need pandas, matplotlib and seaborn) and results |
| `tests/` | tests, on an in-memory Kubernetes API |

License: CC BY-NC-SA 4.0.
