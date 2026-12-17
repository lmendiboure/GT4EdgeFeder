import json
import os
import threading
import time
import uuid
from types import SimpleNamespace as NS


class ApiException(Exception):
    def __init__(self, status):
        super().__init__(f"HTTP {status}")
        self.status = status


LOCK = threading.RLock()
PODS = {}       # name -> pod
EVENTS = []     # (type, pod snapshot)


def _copy(pod):
    return NS(metadata=NS(**vars(pod.metadata)), spec=NS(**vars(pod.spec)), status=NS(phase=pod.status.phase))


def _emit(kind, pod):
    EVENTS.append((kind, _copy(pod)))


def _phase(pod, phase):
    with LOCK:
        if PODS.get(pod.metadata.name) is pod:
            pod.status.phase = phase
            _emit("MODIFIED", pod)


def _later(delay, function, *args):
    timer = threading.Timer(delay, function, args)
    timer.daemon = True
    timer.start()


class CoreV1Api:
    def list_node(self):
        n = int(os.environ.get("FAKE_K8S_NODES", 2))
        return NS(items=[NS(metadata=NS(name="minikube" if i == 0 else f"minikube-m{i + 1:02d}"))
                         for i in range(n)])

    def list_namespaced_pod(self, namespace, field_selector=None):
        with LOCK:
            pods = [_copy(p) for p in PODS.values()]
        if field_selector:
            node = field_selector.split("spec.nodeName=")[1]
            pods = [p for p in pods if p.spec.node_name == node]
        return NS(items=pods)

    def create_namespaced_pod(self, namespace, body):
        meta, name = body["metadata"], body["metadata"]["name"]
        annotations = meta.get("annotations")
        if annotations and not all(isinstance(v, str) for v in annotations.values()):
            raise ApiException(400)     # the API only accepts text
        with LOCK:
            if name in PODS:
                raise ApiException(409)
            pod = NS(metadata=NS(name=name, annotations=annotations, uid=str(uuid.uuid4())),
                     spec=NS(node_name=body["spec"]["nodeName"]), status=NS(phase="Pending"))
            PODS[name] = pod
            _emit("ADDED", pod)
        if os.environ.get("FAKE_K8S_LOG") and annotations:
            with open(os.environ["FAKE_K8S_LOG"], "a") as f:
                f.write(json.dumps({"name": name, "node": pod.spec.node_name, **annotations}) + "\n")
        fail = os.environ.get("FAKE_K8S_FAIL")
        duration = float(os.environ.get("FAKE_K8S_SECONDS", 0.3))
        end = "Failed" if fail and fail in name else "Succeeded"
        _later(0.02, _phase, pod, "Running")
        _later(0.02 + duration, _phase, pod, end)
        _later(0.1 + duration, _phase, pod, end)        # as observed on Minikube

    def delete_namespaced_pod(self, name, namespace, grace_period_seconds=None):
        def remove(pod):
            with LOCK:
                if PODS.get(name) is pod:
                    del PODS[name]
                    _emit("DELETED", pod)
        _later(0.2, remove, PODS[name])
