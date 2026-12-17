import time

from . import client


class Watch:
    count = 0

    def stream(self, function, namespace, timeout_seconds=None):
        Watch.count += 1
        number, start = Watch.count, time.monotonic()
        with client.LOCK:
            position = len(client.EVENTS)
            existing = [("ADDED", client._copy(p)) for p in client.PODS.values()]
        for kind, pod in existing:
            yield {"type": kind, "object": pod}
        while True:
            if timeout_seconds and time.monotonic() - start > min(timeout_seconds, 0.5):
                if number % 2:
                    raise client.ApiException(410)
                return
            while position < len(client.EVENTS):
                kind, pod = client.EVENTS[position]
                position += 1
                yield {"type": kind, "object": pod}
            time.sleep(0.005)
