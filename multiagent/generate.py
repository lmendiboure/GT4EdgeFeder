"""Play episodes off-line, on the simulated cluster. Same agents, options and files as
`main.py --agents`, which plays them on Minikube.

    python3 -m multiagent.generate --config config-4 --episodes 20 --agents cooperative
    python3 -m multiagent.generate --config config-2 --agents llm,reciprocal --payoff service
"""
from __future__ import annotations

import argparse

from .runner import Recorder, add_agent_arguments, add_game_arguments, make_env, run_episode
from .scenario import WORKLOAD_MODES, load_scenario


def add_workload_arguments(parser, config):
    parser.add_argument("--config", default=config, help="file of config/ or path to a YAML")
    parser.add_argument("--mode", default="uniform", choices=WORKLOAD_MODES,
                        help="where the requests arrive")
    parser.add_argument("--load", type=float, default=1.0, help="multiplier on the arrivals")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--agents", default="cooperative",
                        help="one policy for all the operators, or one per operator, comma separated")
    add_agent_arguments(parser)
    add_workload_arguments(parser, "config-4")
    add_game_arguments(parser)
    parser.add_argument("--episodes", type=int, default=10)
    parser.add_argument("--seed", type=int, default=0, help="episode k uses the workload seed + k")
    parser.add_argument("--dataset", help="replay this pods_dataset.csv (one episode)")
    args = parser.parse_args(argv)
    if args.dataset and args.episodes != 1:
        parser.error("--dataset replays a fixed workload: use --episodes 1")

    env = make_env(args)
    with Recorder(args.out, vars(args)) as recorder:
        for k in range(args.episodes):
            seed = args.seed + k
            scenario = load_scenario(args.config, seed, args.mode, args.load, args.dataset, args.epoch_ms)
            run_episode(env, scenario, args.agents.split(","), recorder, k, seed, args.shuffle)
    recorder.report()


if __name__ == "__main__":
    main()
