"""In-memory stand-in for the parts of the kubernetes package used by the testbed, so that
main.py can be tested without a cluster. Reproduces what matters to the code: pod phases,
a second "Succeeded" event for each pod, watches closed by the server (410), name conflicts,
pods that take time to terminate.

Environment: FAKE_K8S_NODES (number of nodes), FAKE_K8S_SECONDS (duration of a pod),
FAKE_K8S_FAIL (pods whose name contains this text fail), FAKE_K8S_LOG (file of created pods)
"""
