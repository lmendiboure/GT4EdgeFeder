"""Reduce the repeated game to a normal-form game between strategies.

Each operator picks one policy for the whole episode. Every profile is simulated on the
same workloads (off-line: it takes strategies^operators episodes), which gives a payoff table, its pure Nash equilibria and the welfare optimum.

    python3 -m multiagent.metagame --config config-2 --payoff service \\
        --strategies cooperative,selfish:0.75,local_only --seeds 5
"""
from __future__ import annotations

import argparse
import itertools
import json
from pathlib import Path

from .generate import add_workload_arguments
from .policies import make_policy
from .runner import add_game_arguments, make_env, play
from .scenario import load_scenario


def payoff_table(env, scenarios, strategies, max_profiles=5000):
    """{profile: (payoff of each operator)}, averaged over the scenarios."""
    operators = list(scenarios[0].operators)
    if len(strategies) ** len(operators) > max_profiles:
        raise ValueError(f"{len(strategies)}^{len(operators)} profiles is more than "
                         f"{max_profiles}: use fewer strategies or operators")
    table = {}
    for profile in itertools.product(strategies, repeat=len(operators)):
        total = [0.0] * len(operators)
        for s, scenario in enumerate(scenarios):
            policies = {op: make_policy(name, scenario.operators[op], s * 1000 + i)
                        for i, (op, name) in enumerate(zip(operators, profile))}
            _, rows = play(env, scenario, policies)
            for i, op in enumerate(operators):
                total[i] += rows[op]["payoff"] / len(scenarios)
        table[profile] = tuple(total)
    return operators, table


def deviations(profile, i, strategies):
    return [profile[:i] + (s,) + profile[i + 1:] for s in strategies if s != profile[i]]


def pure_nash(table, strategies, eps=1e-9):
    """Profiles where no operator gains more than eps by deviating alone."""
    return [p for p, pay in table.items()
            if all(table[q][i] <= pay[i] + eps
                   for i in range(len(p)) for q in deviations(p, i, strategies))]


def welfare_potential_gap(table, strategies):
    """Largest |change of the deviator's payoff - change of the total payoff| over all
    unilateral deviations. 0 means the total payoff is an exact potential of this game."""
    return max(abs((table[q][i] - pay[i]) - (sum(table[q]) - sum(pay)))
               for p, pay in table.items() for i in range(len(p))
               for q in deviations(p, i, strategies))


def exact_potential_gap(table, strategies):
    """Monderer & Shapley (1996), Thm 2.8: an exact potential (of any form) exists iff the
    deviators' gains sum to 0 along every 4-cycle. Returns the largest |sum|."""
    gap = 0.0
    for p in table:
        for i, j in itertools.combinations(range(len(p)), 2):
            for q in deviations(p, i, strategies):
                for r in deviations(q, j, strategies):
                    s = r[:i] + (p[i],) + r[i + 1:]
                    gap = max(gap, abs(table[q][i] - table[p][i] + table[r][j] - table[q][j]
                                       + table[s][i] - table[r][i] + table[p][j] - table[s][j]))
    return gap


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    add_workload_arguments(parser, "config-2")
    add_game_arguments(parser)
    parser.add_argument("--strategies", default="cooperative,selfish:0.75,local_only")
    parser.add_argument("--seeds", type=int, default=5, help="workloads averaged per profile")
    parser.add_argument("--seed", type=int, default=0, help="first workload seed")
    parser.add_argument("--out", default="metagame.json")
    args = parser.parse_args(argv)

    strategies = args.strategies.split(",")
    scenarios = [load_scenario(args.config, args.seed + k, args.mode, args.load,
                               epoch_ms=args.epoch_ms)
                 for k in range(args.seeds)]
    operators, table = payoff_table(make_env(args), scenarios, strategies)
    nash = pure_nash(table, strategies)
    best = max(table, key=lambda p: sum(table[p]))
    result = {
        "settings": vars(args), "operators": operators, "strategies": strategies,
        "payoffs": [{"profile": p, "payoff": pay, "welfare": sum(pay)} for p, pay in table.items()],
        "pure_nash": nash, "welfare_optimum": best,
        "welfare_potential_gap": welfare_potential_gap(table, strategies),
        "exact_potential_gap": exact_potential_gap(table, strategies),
    }
    Path(args.out).write_text(json.dumps(result, indent=2))

    print(f"Operators: {', '.join(operators)}")
    for p, pay in table.items():
        mark = " <- Nash" if p in nash else ""
        mark += " <- best welfare" if p == best else ""
        print(f"  {' | '.join(p):45s} {'  '.join(f'{x:8.2f}' for x in pay)}   sum {sum(pay):8.2f}{mark}")
    print(f"Pure Nash equilibria: {len(nash)}. Written to {args.out}")


if __name__ == "__main__":
    main()
