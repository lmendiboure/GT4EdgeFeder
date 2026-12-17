"""Where the requests run. The game only needs five operations from a cluster:

    start(scenario)                   begin an episode, the clock is at 0
    now()                             time since the start of the episode, in ms
    wait(until_ms)                    sleep until that time, return the actual time
    launch(request, host, waiting)    start a request on an operator
    finished()                        [(request id, finish time in ms, success)] since the last call
    stop()                            end of the episode
"""
from __future__ import annotations

import heapq
import queue
import threading
import time
from datetime import datetime, timedelta


class SimulatedCluster:
    """Virtual time, processing delays read from the YAML. To prepare agents off-line."""
    real_time = False

    def start(self, scenario):
        self._scenario, self._now, self._running = scenario, 0, []

    def now(self):
        return self._now

    def wait(self, until_ms):
        self._now = max(self._now, until_ms)
        return self._now

    def launch(self, request, host, waiting):
        finish = self._now + self._scenario.processing_ms(request, host)
        heapq.heappush(self._running, (finish, request.id))

    def finished(self):
        done = []
        while self._running and self._running[0][0] <= self._now:
            finish, request_id = heapq.heappop(self._running)
            done.append((request_id, finish, True))
        return done

    def stop(self):
        pass


class KubernetesCluster:
    """The Minikube testbed: every hosted request is a real pod, pinned to the node of the
    operator that won it, created and watched with the code of functions/.

    stall_s: give up if pods are running and none has completed for this long.
    """
    real_time = True

    def __init__(self, config, api=None, stall_s=300):
        from kubernetes import client, config as kube_config
        if api is None:
            kube_config.load_kube_config()
            api = client.CoreV1Api()
        self.config, self.api, self.stall_s = config, api, stall_s

    def start(self, scenario):
        from functions.utils import get_available_nodes
        missing = set(scenario.operators) - set(get_available_nodes(self.api))
        if missing:
            raise RuntimeError(f"operators without a node in the cluster: {sorted(missing)}. Was "
                               "start-minikube.sh run with the same configuration?")
        self._wait_for_empty_namespace()
        self._running, self._events, self._error = set(), queue.Queue(), None
        self._stop = threading.Event()
        self._t0, self._wall = time.monotonic(), datetime.now()
        self._progress = 0
        threading.Thread(target=self._watch, args=(self._stop, self._events), daemon=True).start()

    def now(self):
        return int((time.monotonic() - self._t0) * 1000)

    def wait(self, until_ms):
        time.sleep(max(0, until_ms - self.now()) / 1000)
        return max(self.now(), until_ms)

    def launch(self, request, host, waiting):
        from functions.pods_manager import get_pod_config, launch_pod
        pod = get_pod_config(self.config, [None, request.id, request.app, request.qos,
                                           request.origin, request.ran_delay_ms])
        arrival = self._wall + timedelta(milliseconds=request.arrival_ms)
        launch_pod(self.config, host, pod, self.api, arrival.isoformat(),
                   queuing_delay=self.now() - request.arrival_ms, waiting_number=waiting)
        self._running.add(request.id)
        self._progress = self.now()

    def finished(self):
        done = []
        while not self._events.empty():
            name, finish, success = self._events.get()
            if name in self._running:
                self._running.remove(name)
                self._progress = self.now()
                done.append((name, finish, success))
        if self._error:
            raise RuntimeError("the pod watcher stopped") from self._error
        if self._running and self.now() - self._progress > self.stall_s * 1000:
            raise TimeoutError(f"no pod completed for {self.stall_s} s, still running: "
                               f"{sorted(self._running)}")
        return done

    def stop(self):
        self._stop.set()

    def _watch(self, stop, events):
        from functions.watcher import record_finished_pod, stream_finished_pods
        try:
            for pod in stream_finished_pods(self.api, self.config["namespace"], stop):
                events.put((pod.metadata.name, self.now(), pod.status.phase == "Succeeded"))
                record_finished_pod(self.config["results_file_pods"], pod)
        except Exception as e:      # reported to the game by finished()
            self._error = e

    def _wait_for_empty_namespace(self, timeout_s=120):
        """Pods deleted by the previous phase may still be terminating and use the same names."""
        deadline = time.monotonic() + timeout_s
        while self.api.list_namespaced_pod(namespace=self.config["namespace"]).items:
            if time.monotonic() > deadline:
                raise TimeoutError(f"namespace {self.config['namespace']} still contains pods")
            time.sleep(0.5)
