#!/usr/bin/env python3

import threading
from functions.watcher import watch_nodes,watch_pods, warmup_watcher
from functions.utils import delete_pods, clean_experiment_files, load_config, rename_results_files
from functions.nodes_manager import multi_parameter_cooperative_node_selector, multi_parameter_partial_selfish_node_selector, mono_parameter_partial_selfish_node_selector, run_experimentation
from functions.warmup import launch_warmup_pods_on_all_nodes
from multiagent.cluster import KubernetesCluster
from multiagent.runner import Recorder, add_agent_arguments, add_game_arguments, make_env, run_episode
from multiagent.scenario import ROOT, load_scenario
import random
import argparse

# Centralized solutions of the paper
SOLUTIONS = {
    "cooperative": multi_parameter_cooperative_node_selector,
    "selfish": multi_parameter_partial_selfish_node_selector,
    "mono_selfish": mono_parameter_partial_selfish_node_selector,
}


def run_solution(solution, stop_event):
    """Run one of the centralized solutions, until the pods watcher has seen all the pods complete."""
    pods_watcher_thread = threading.Thread(target=watch_pods, args=(stop_event,))
    pods_watcher_thread.start()
    run_experimentation(SOLUTIONS[solution], stop_event)
    pods_watcher_thread.join()


def run_agents(args, config_data, experiment_number, recorder):
    """Run the federation with one agent per operator, until all the requests are settled."""
    if args.seed is None:
        # Same workload as the centralized solutions
        scenario = load_scenario("temp-config", dataset=ROOT / "data" / config_data["pods_dataset_file"], epoch_ms=args.epoch_ms)
        seed = experiment_number
    else:
        seed = args.seed + experiment_number - 1
        scenario = load_scenario("temp-config", seed=seed, epoch_ms=args.epoch_ms)
    env = make_env(args, KubernetesCluster(config_data))
    run_episode(env, scenario, args.agents.split(","), recorder, experiment_number, seed, args.shuffle, args.decision_timeout)


def run_experiments(args, config_data, recorder=None):

    for experiment_number in range(1, args.num_experiments + 1):

        # Clean environment
        print("******Cleaning previous experiments******\n")
        print("-> Deleting pods remaining from previous experiment (if any)\n")
        delete_pods()
        print("Done.\n")
        print("-> Empty results files remaining from previous experiment (if any)\n")
        clean_experiment_files()
        print("Done.\n")

        # Running warmup phase
        print("******Warm Up Phase******\n")
        print("-> Initiating a pod on each node\n")
        launch_warmup_pods_on_all_nodes(config_data['namespace'])
        print("\nDone.\n")
        print("-> Check that pods are completed properly. Could take a few seconds/minutes if images need to be pulled.\n")
        warmup_watcher()
        print("\n-> Delete these pods.\n")
        delete_pods()
        print("Done.\n")

        # Running new experiment
        print("******Starting new experiment******\n")

        # Initialize randomness sequences
        random.seed(config_data["reproductible_seed"]) # Initialize PRNG for reproductibility purposes

        # Run a thread measuring nodes stats
        stop_event = threading.Event()
        nodes_watcher_thread = threading.Thread(target=watch_nodes, args=(stop_event,))
        nodes_watcher_thread.start()

        try:
            if args.agents:
                run_agents(args, config_data, experiment_number, recorder)
            else:
                run_solution(args.solution, stop_event)
        finally:
            stop_event.set()
            nodes_watcher_thread.join()
            print("******Cleaning experiment******\n")
            print("-> Deleting pods of the experiment (if any)\n")
            delete_pods()

        print("******All pods have been processed. Experiment is finished. Data can be found within the results folder.******\n")
        rename_results_files(experiment_number)


if __name__ == '__main__':

    parser = argparse.ArgumentParser(description="Run Kubernetes experiment multiple times.")
    parser.add_argument('num_experiments', type=int, help='Number of times to run the experiment')
    parser.add_argument('--solution', default="selfish", choices=SOLUTIONS, help='Centralized solution to run (ignored with --agents)')
    agents = parser.add_argument_group('agents', 'One agent per operator, see multiagent/README.md')
    agents.add_argument('--agents', help='Policy of all the operators, or one per operator, comma separated (e.g. llm,reciprocal)')
    agents.add_argument('--decision-timeout', type=float, default=30, help='Seconds given to the agents at each epoch; a late operator does not bid')
    agents.add_argument('--seed', type=int, help='Generate a new workload for each experiment (seed, seed + 1...) instead of using the pods dataset')
    add_agent_arguments(agents)
    add_game_arguments(agents)
    args = parser.parse_args()

    # Written by scripts/start-minikube.sh: the configuration of the running cluster
    config_data = load_config("temp-config.yaml")

    if args.agents:
        with Recorder(args.out, {**vars(args), "config": config_data}) as recorder:
            run_experiments(args, config_data, recorder)
        recorder.report()
    else:
        run_experiments(args, config_data)
