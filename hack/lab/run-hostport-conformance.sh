#!/bin/bash
set -euo pipefail
[[ $# == 4 ]] || {
    echo 'Usage: run-hostport-conformance.sh kubeconfig e2e.test report-dir expected-kind-cluster' >&2
    exit 2
}
kubeconfig=$(realpath "$1")
binary=$(realpath "$2")
report=$(realpath -m "$3")
cluster=$4
[[ $cluster =~ ^portmap-[a-z0-9-]+$ && -x $binary && ! -e $report ]] || {
    echo 'Use a dedicated portmap-* kind cluster and a new report directory.' >&2; exit 1;
}
context=$(kubectl --kubeconfig "$kubeconfig" config current-context)
[[ $context == "kind-$cluster" ]] || { echo 'Unexpected kubeconfig context.' >&2; exit 1; }
nodes=$(kubectl --kubeconfig "$kubeconfig" get nodes -o json)
python3 -c 'import json,sys; d=json.load(sys.stdin); prefix="kind://docker/"+sys.argv[1]+"/"; assert d["items"] and all(n["spec"].get("providerID", "").startswith(prefix) for n in d["items"]), "Not the expected isolated kind nodes"' "$cluster" <<<"$nodes"
mkdir -p "$report"
printf '%s\n' "$nodes" >"$report/nodes-before.json"
kubectl --kubeconfig "$kubeconfig" version -o json >"$report/version.json"
set +e
"$binary" --kubeconfig="$kubeconfig" --provider=local \
    --ginkgo.focus='\[sig-network\] HostPort.*validates that there is no conflict' \
    --ginkgo.fail-on-empty --ginkgo.no-color --report-dir="$report" >"$report/run.log" 2>&1
result=$?
set -e
kubectl --kubeconfig "$kubeconfig" get nodes -o json >"$report/nodes-after.json"
printf 'Official HostPort conformance exit status: %s\nReport: %s\n' "$result" "$report"
tail -8 "$report/run.log" | cut -c1-250
exit "$result"
