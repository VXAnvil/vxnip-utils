# vxnip-utils

[![CI](https://github.com/VXAnvil/vxnip-utils/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/VXAnvil/vxnip-utils/actions/workflows/ci.yml?query=branch%3Amain)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-green)](LICENSE)

Installers, the cluster setup skill and lab tooling for [VXNIP](https://github.com/VXAnvil/cluster-api-provider-vxnip), the Cluster API infrastructure provider for existing Linux machines. The provider repository holds the controller, its API and the node Agent protocol. This repository holds everything that installs, packages and operates it:

- The one-command entry points [`install-node.sh`](install-node.sh), [`install-manager.sh`](install-manager.sh) and [`uninstall.sh`](uninstall.sh), each with a `.sha256` file. They are generated from `scripts/node-install.py`, `scripts/manager-install.py` and `scripts/manager-remove.py`.
- The portable [`vxnip-cluster` skill](skills/vxnip-cluster/SKILL.md) and the tooling that builds and publishes its native runtimes.
- NVKE management bundle packaging, worker preparation, network configuration and recovery scripts under `scripts/`, with deployment inputs under `config/`. The NVKE deploy target `deploy/vxnip` stays in the provider and is fetched with the other provider files.
- Optional lab helpers under [`hack/lab/`](hack/lab/README.md) and validation results under `docs/`.

The manager OS check accepts Ubuntu 24.04 and newer without an upper version limit. Node installers also retain Ubuntu 22.04 compatibility. Dependency, resource and existing-allocation checks still apply.

New Agent sites default to `--network-mode mixed`: use LAN, company VPN or Tailscale in any combination, with bidirectional routing supplied by the user. Tailscale is optional; `100.x` does not imply it must be installed. Explicit `lan` and `tailscale` modes retain their scoped route automation. Agent installation/polling uses authenticated HTTPS and needs no management-side SSH. Kubernetes API, SPIRE and Pod transport still require their own reachable paths. See [mixed networks and worker IP recovery](docs/mixed-network-address-recovery.md) for endpoints, MTU, commands and the coordinated recovery contract.

For a fresh installation after retirement, remove the workload CP on A, finish `install-node.sh --retire` locally on each released Worker, then remove the manager. Completed manager state and peer recovery files are archived automatically; the original installation commands can create a new site with new invitations. Models in independent host directories, GPU software and shared runtimes are preserved. See [retirement and reinstallation](docs/agent-enrollment.md#retire-and-install-again).

## Provider files

Some scripts here need files that belong to the provider, such as the root-owned helper `scripts/vxnip-kubeadm`, the discovery probe, the node Agent, the CRDs and RBAC. They are not committed here. [`config/provider-pin.json`](config/provider-pin.json) names one provider commit, and [`config/provider-files.txt`](config/provider-files.txt) lists the files to take from it.

```bash
make provider
```

This runs `scripts/fetch-provider.sh`. It checks out the pinned commit in `.provider/` (reused on later runs) and copies each listed file to the same path in this tree, so scripts, tests and bundles find them where they always were. Set `VXNIP_PROVIDER_ROOT` to use an existing provider checkout instead; it must be at exactly the pinned commit. The copies, `.provider/` and `.provider-files.stamp` are ignored by Git.

`scripts/fetch-provider.sh --check` verifies, offline, that the copies match the pin. Build and test commands run it first and stop with "run scripts/fetch-provider.sh" when the files are missing or stale. To move to a new provider commit, edit the pin, run `make provider`, then run the checks below.

Management bundles keep the merged layout under `provider/`, so installed sites and bundle consumers do not need this step.

## Documentation

| Guide | Contents |
| --- | --- |
| [Agent installation](docs/agent-enrollment.md) | Agent manager setup, one-command node installation, automatic NVIDIA dependencies, removal and teardown |
| [Mixed networks and worker IP recovery](docs/mixed-network-address-recovery.md) | Optional Tailscale, user-owned connectivity, authenticated worker renumbering and recovery limits |
| [Cluster setup skill](docs/cluster-skill.md) | Codex/Claude Code setup from prebuilt runtimes, mixed architectures, LAN/optional Tailscale and read-only cluster inspection |
| [Prepare public inputs](docs/public-inputs.md) | Fresh Ubuntu: fixed source, verified tools, node artifacts and management bundle |
| [NVKE setup](docs/nvke-quickstart.md) | Management site, worker enrollment, Docker control plane and GPU worker example |
| [Operations](docs/operations.md) | Images and bundles, terminal configuration, diagnostics and recovery |
| [Automatic recovery](docs/automatic-recovery.md) | Lab boot failures and identity recovery |
| [HostPort](docs/hostport.md) | The OVN local gateway portmap chain |
| [Kubernetes conformance](docs/conformance.md) | Run the Conformance suite with Hydrophone; [v1.36.3 result](docs/conformance/v1.36.3/README.md): 446 of 446 passed |
| [Examples](examples/README.md) | Docker control-plane image and GPU worker layout |

Validation reports: [cluster skill](docs/cluster-skill-validation.md), [Agent enrollment](docs/validation-agent-enrollment.md), [node installer](docs/validation-node-installer.md), [HostPort](docs/validation-hostport.md) and [installers on 2026-12-03](docs/installer-validation-20261203.md). Skill release notes are in [docs/cluster-skill-release-notes.md](docs/cluster-skill-release-notes.md).

Provider documentation, including the [Agent protocol](https://github.com/VXAnvil/cluster-api-provider-vxnip/blob/main/docs/agent-enrollment.md), [development and examples](https://github.com/VXAnvil/cluster-api-provider-vxnip/blob/main/docs/development.md) and [compatibility](https://github.com/VXAnvil/cluster-api-provider-vxnip/blob/main/docs/compatibility.md), is in the provider repository.

## Run the checks

Use Python 3, Bash, Git, Make and jq. Tool versions are pinned in `.github/ci-versions.env`; ActionLint and ShellCheck are downloaded from release assets whose digests are pinned in `.github/ci-tool-checksums.txt`.

```bash
make tools
make lint
make provider
make test
make build
make verify-generated
```

- `make lint` checks workflows with ActionLint, runs ShellCheck at error level and `bash -n` on every shell script, and parses every Python file. It skips the copied provider files.
- `make test` runs every Python test suite, including `scripts/test_provider_contract.py`, which checks this repository against the pinned provider source: the helper's sudoers rule, the Agent bootstrap fields, the helper hash label and the machine ID hash. Management bundle tests run on Linux only and are skipped on macOS.
- `sudo -n python3 scripts/test_cluster_egress_netns.py --require` checks egress in isolated Linux network namespaces. CI runs it after `make test`; it needs root.
- `make build` packages the skill and the node installer into `.ci-output/`.
- `make verify-generated` regenerates the one-command entry points and fails if they differ from the committed files. Commit the intended changes.

CI runs these on GitHub-hosted runners and does not connect to real hosts or GPUs. The final check is named **`gate`**; it fails unless lint, test and build all succeeded.

## Releases

Pushing a `runtime-v*` tag publishes native AMD64/ARM64 runtimes, and a `skill-v*` tag publishes the skill ZIP, from this repository. Both require a successful CI run for the exact tagged commit, from a `main` push or a manual run in this repository.

Releases published before the split, up to `runtime-v0.3.0-rc.3` and `skill-v0.3.0-rc.5`, stay in the [provider repository](https://github.com/VXAnvil/cluster-api-provider-vxnip/releases), and their URLs keep working.

## License

[Apache License 2.0](LICENSE).
