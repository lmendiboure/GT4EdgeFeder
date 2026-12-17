import time
import sys
from kubernetes import client, config, watch
from urllib3.exceptions import HTTPError
from datetime import datetime
from functions.utils import load_config, convert_memory_usage_to_megabytes, parse_memory_string, write_to_csv, compute_pods_number, get_available_nodes, get_node_resources_infos
import random
import threading
from datetime import datetime


def stream_finished_pods(api_instance, namespace, stop_event):
    """
    Watch the pods of the experiment and yield each of them once, when it has succeeded or failed.
    Kubernetes sends several events for a completed pod: only the first one counts.
    """
    finished = set()
    while not stop_event.is_set():
        try:
            # The API server closes watches regularly: reconnecting lists all the pods again, so nothing is missed
            for event in watch.Watch().stream(api_instance.list_namespaced_pod, namespace=namespace, timeout_seconds=60):
                if stop_event.is_set():
                    return
                pod = event['object']
                # Pods without this annotation do not belong to the experiment (warm up)
                if 'arrival_time' not in (pod.metadata.annotations or {}) or pod.metadata.uid in finished:
                    continue
                if event['type'] != "DELETED":
                    print(f"Pod {pod.metadata.name} is now {pod.status.phase} on node {pod.spec.node_name}.")
                if pod.status.phase in ("Succeeded", "Failed"):
                    finished.add(pod.metadata.uid)
                    yield pod
        except client.ApiException as e:
            if e.status != 410:  # 410: the watch is too old, start a new one
                raise
        except HTTPError:  # Connection lost
            time.sleep(1)


def record_finished_pod(results_file_pods, pod):
    """
    Add a completed pod to the results file. E2E delay: from the arrival of the request to the completion of the pod.
    """
    now = datetime.now()
    infos = pod.metadata.annotations
    elapsed_time = ""
    if pod.status.phase == "Succeeded":
        elapsed_time = int((now - datetime.fromisoformat(infos['arrival_time'])).total_seconds() * 1000)  # Convert to milliseconds
    write_to_csv(results_file_pods, [now.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3], pod.metadata.name, pod.status.phase,
                                     pod.spec.node_name, infos['initial_node'], infos['transmission_delay'], infos['inter_node_delay'],
                                     elapsed_time, infos.get('queuing_delay', ""), infos.get('waiting_number', "")])


def watch_pods(stop_event):
    """
    Log the completed pods to a CSV file. Sends a "Stop Experiment" event when all pods have been processed (ie. number of pods completed is equal to the number of pods in the experiment file).
    """
    try:
        config_data = load_config("temp-config.yaml")
        results_file_pods = config_data.get('results_file_pods', 'data.csv')
        expe_pods_number = compute_pods_number(config_data["pods_dataset_file"])
        processed_pods_number = 0

        config.load_kube_config()
        api_instance = client.CoreV1Api()

        for pod in stream_finished_pods(api_instance, config_data['namespace'], stop_event):
            record_finished_pod(results_file_pods, pod)
            processed_pods_number += 1
            if processed_pods_number == expe_pods_number:
                break

    except Exception as e:
        # Handle any exceptions and print error message
        print(f"Error watching pods:", e)

    finally:
        stop_event.set()


def warmup_watcher():
    """
    Watch a specific number of pods. Aims to verify that experimentations can properly work on the considered machine. Also aims to avoid potential network issues at experimentation start.
    """
    try: 

        # Load configuration data from the YAML file
        config_data = load_config("temp-config.yaml")
        # Get the namespace from the configuration data
        namespace = config_data['namespace']
                
        # Kubernetes sends several events for a completed pod, and the pods of the previous
        # experiment may still be terminating: count each warm up pod once
        completed_pods = set()

        # Load Kubernetes configuration from default location
        config.load_kube_config()
        
        # Create a client to interact with the Kubernetes API
        api_instance = client.CoreV1Api()

        # Get nodes number
        nodes = get_available_nodes(api_instance)
        pods_number = len(nodes)

        # Initialize a watch stream
        w = watch.Watch()

        # Iterate over events in the watch stream
        for event in w.stream(api_instance.list_namespaced_pod, namespace=namespace):
            # Extract pod name and phase from the event
            pod_name = event['object'].metadata.name
            pod_phase = event['object'].status.phase
            running_node = event['object'].spec.node_name
            if not pod_name.startswith("warmup-pod-") or pod_name in completed_pods:
                continue

            if pod_phase == "Succeeded":
                print(f"Pod {pod_name} is now Completed on node {running_node}.")
                completed_pods.add(pod_name)
                if len(completed_pods)==pods_number:
                    break
            
            # So far only get the info for failed pods.         
            elif pod_phase == "Failed": 
                print(f"Pod {pod_name} has Failed on node {running_node}.")
                raise Exception("Error while running warm up phase. Please try again.")
    
    except Exception as e:
        # Handle any exceptions and print error message
        print(f"Error watching pods:", e)


def get_cluster_node_usage(api_instance, config_data):
    """Get the ephemeral storage usage for all nodes in the Kubernetes cluster."""
    try:
	# Retrieve infos from config file
        namespace = config_data['namespace']

        storage_data = {}
        cpu_data = {}
        ram_data = {}
        nodes = api_instance.list_node().items
        # Compute usage for each node
        for index, node in enumerate(nodes):
            # Get Node Info
            node_name = node.metadata.name
            node_cpu, node_ram, node_storage= get_node_resources_infos(config_data, index)

            # Store load values
            total_storage_used = 0
            total_cpu_used = 0
            total_ram_used = 0

            pods = api_instance.list_namespaced_pod(namespace=namespace, field_selector=f"spec.nodeName={node_name}").items
	    # Get pods infos to determine the used resources
            for pod in pods:
                if pod.status.phase == "Running" or pod.status.phase == "Pending":
                    for pod_config in config_data.get('pods_config', []):
                        if pod.metadata.name.startswith(pod_config['name']):
                            pod_storage_usage = pod_config['storage']
                            total_storage_used += pod_storage_usage
                            if "bu" in pod.metadata.name:
                                # Kubernetes, allocates a variable amount for burstable between Max/2 and Max
                                pod_cpu_usage = pod_config['CPU']
                                total_cpu_used += pod_cpu_usage/1000
                                pod_ram_usage = pod_config['RAM']
                                total_ram_used += pod_ram_usage    
                            elif "gu" in pod.metadata.name:
                                pod_cpu_usage = pod_config['CPU']
                                total_cpu_used += pod_cpu_usage/1000
                                pod_ram_usage = pod_config['RAM']
                                total_ram_used += pod_ram_usage   
                            elif "be" in pod.metadata.name:
                                # Kubernetes, allocates a variable amount for best effort between Max/4 and Max
                                pod_cpu_usage = pod_config['CPU']
                                total_cpu_used += pod_cpu_usage/1000
                                pod_ram_usage = pod_config['RAM']
                                total_ram_used += pod_ram_usage    
                            
	    # Store data for each node (With Minikube, load levels can rise to around 105%, so we minimise to display 100 at max.)	
            storage_data[node_name] = min((total_storage_used/node_storage)*100,100)
            cpu_data[node_name] = min((total_cpu_used/node_cpu)*100,100)
            ram_data[node_name] = min((total_ram_used/node_ram)*100,100)
            
        return storage_data, cpu_data, ram_data

    except Exception as e:
        print(f"Error retrieving cluster node usage information:", e)
        return None


def get_nodes_utilization(config_data,output_file=None):
    """Get CPU, RAM, and ephemeral storage utilization for all nodes in the Kubernetes cluster."""
    try:
        
        config.load_kube_config()  
                
        api_instance = client.CoreV1Api()
        
        nodes = api_instance.list_node().items
        # Compute usage
        storage_data, cpu_data, ram_data = get_cluster_node_usage(api_instance, config_data)
       
        if output_file:
            timestamp = datetime.now()
            for node in nodes:
                # Retrieve and store infos
                node_name = node.metadata.name
                cpu_utilization_rate = cpu_data.get(node_name, 0)
                ram_utilization_rate = ram_data.get(node_name, 0)
                storage_utilization_rate = storage_data.get(node_name, 0)
                write_to_csv(output_file, (timestamp, node_name, cpu_utilization_rate, ram_utilization_rate, storage_utilization_rate))
        return storage_data, cpu_data, ram_data
    except Exception as e:
        print(f"Error getting node utilization:", e)

    
    
def watch_nodes(stop_event):
    """
    Get nodes data for a specific namespace.Complete data result file every second.
    """
    config_data = load_config("temp-config.yaml")
    results_file_nodes = config_data.get('results_file_nodes', 'data.csv') 
        
    while not stop_event.is_set():
        storage_data, cpu_data, ram_data = get_nodes_utilization(config_data,output_file=results_file_nodes)
        print(f"Storage:{storage_data}, CPU:{cpu_data}, RAM:{ram_data}")
        time.sleep(0.5)
