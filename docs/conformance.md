# Run Kubernetes conformance

This runs the Kubernetes Conformance suite against a VXNIP workload cluster with [Hydrophone](https://github.com/kubernetes-sigs/hydrophone). It is how the [v1.36.3 result](conformance/v1.36.3/README.md) was produced. With four parallel processes the suite takes about 50 minutes.

## Requirements

- A workload cluster with at least two workers. The suite needs two schedulable nodes without `NoSchedule` or `NoExecute` taints.
- `kubectl` and Hydrophone v0.8.0 on a machine with the workload kubeconfig. Run Hydrophone where it can keep running for an hour, for example under `nohup` or in `tmux`.
- No other changes to the cluster while the suite runs.

```bash
export KUBECONFIG=~/.config/vxnip/sites/<site>/workload.kubeconfig
```

## Prepare the cluster

### Keep the Docker control plane out of the run

The Docker control plane runs with `--cpus 3 --memory 4g`, but its kubelet reports the host's capacity. Two `[Disruptive]` tests taint a worker with `NoExecute`; pods evicted from it that tolerate the control-plane taint can be rescheduled onto the control plane, past what the container can hold. Cordon it:

```bash
cp=$(kubectl get nodes -l node-role.kubernetes.io/control-plane -o jsonpath='{.items[0].metadata.name}')
kubectl cordon "$cp"
```

Hydrophone's test pod tolerates every taint, the cordon included. Reserve the control plane's spare capacity with a pause pod so that the scheduler places the test pod on a worker. This prints 90% of what is still unrequested on the node:

```bash
kubectl get node "$cp" -o json > cp-node.json
kubectl get pods -A --field-selector "spec.nodeName=$cp" -o json > cp-pods.json
python3 - cp-node.json cp-pods.json <<'PY'
import json, re, sys
UNIT = {"": 1, "m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}
def q(s):
    m = re.fullmatch(r"([0-9.]+)([a-zA-Z]*)", str(s))
    return float(m.group(1)) * UNIT[m.group(2)]
alloc = json.load(open(sys.argv[1]))["status"]["allocatable"]
cpu, mem = q(alloc["cpu"]), q(alloc["memory"])
for p in json.load(open(sys.argv[2]))["items"]:
    if p["status"].get("phase") in ("Succeeded", "Failed"):
        continue
    for c in p["spec"].get("containers", []):
        r = (c.get("resources") or {}).get("requests") or {}
        cpu -= q(r.get("cpu", 0))
        mem -= q(r.get("memory", 0))
print("cpu: %dm  memory: %dMi" % (max(cpu, 0) * 900, max(mem, 0) * 0.9 / 2**20))
PY
```

```bash
kubectl apply -f - <<EOF
apiVersion: v1
kind: Pod
metadata:
  name: conformance-cp-ballast
  namespace: default
spec:
  nodeName: $cp
  tolerations: [{operator: Exists}]
  terminationGracePeriodSeconds: 0
  containers:
  - name: pause
    image: registry.k8s.io/pause:3.10.2
    resources:
      requests: {cpu: <cpu>, memory: <memory>}
EOF
```

### Lift the worker taint

Bare-metal workers prepared by VXNIP carry `vxnip.nvke.dev/experiment=true:NoSchedule`. Take it off for the run:

```bash
kubectl get nodes -o custom-columns='NODE:.metadata.name,TAINTS:.spec.taints[*].key'
kubectl taint node <worker> vxnip.nvke.dev/experiment:NoSchedule-
```

### Pause workloads and save logs

- Scale to zero the Deployments and StatefulSets that could start pods during the run, for example `kubectl -n <namespace> scale deployment <name> --replicas=0`. A pod left unscheduled for 10 minutes fails two `[Serial]` scheduler tests. Scaling does not stop Jobs or CronJobs; suspend them or let them finish.
- The two `NoExecuteTaintManager` tests taint the worker their test pod runs on with `kubernetes.io/e2e-evict-taint-key:NoExecute`. Every pod on that worker without a matching toleration is then deleted at once, finished (Completed or Error) pods included, and their logs with them. Save the logs you need first. DaemonSet pods are recreated when the taint is removed.

## Run the suite

```bash
hydrophone --conformance -p 4 --kubeconfig "$KUBECONFIG" -o ./results
```

Hydrophone runs `registry.k8s.io/conformance:v<server version>` in a pod with `ginkgo --focus=\[Conformance\] --procs=4` and logs a progress line every 30 seconds. On v1.36.3 the suite runs 446 tests. The last 29 are `[Serial]` and run one at a time, about 19 minutes; one of them waits 5 minutes by design.

If the client loses the test pod's log stream while the pod is still running, re-attach:

```bash
hydrophone --conformance --continue --kubeconfig "$KUBECONFIG" -o ./results
```

## Read the results

Hydrophone downloads `e2e.log` and `junit_01.xml` into the output directory. The summary is at the end of `e2e.log`:

```text
Ran 446 of 7579 Specs in 2882.296 seconds
SUCCESS! -- 446 Passed | 0 Failed | 0 Pending | 7133 Skipped
```

The 7133 skipped specs are the tests outside the Conformance focus.

## Restore the cluster

1. After an interrupted run, run `hydrophone --cleanup`, delete any namespaces labelled `e2e-framework`, and remove a leftover `kubernetes.io/e2e-evict-taint-key` taint; it keeps evicting pods.
2. Put the worker taint back: `kubectl taint node <worker> vxnip.nvke.dev/experiment=true:NoSchedule`.
3. Delete the pause pod and scale the paused workloads back.
4. Keep the Docker control plane cordoned to keep ordinary workloads off it, or run `kubectl uncordon "$cp"`.
