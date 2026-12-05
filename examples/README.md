# Examples

| File | Use |
| --- | --- |
| [nvke-docker-gpu.env.example](nvke-docker-gpu.env.example) | Network layout for a Docker control plane and AMD64 NVIDIA GPU worker |
| [nvke-docker-control-plane.Dockerfile](nvke-docker-control-plane.Dockerfile) | Control-plane image input used by `scripts/build-nvke-control-plane.sh` |

`make provider` also copies the provider's `kubeadm-two-vm.yaml.tmpl` and `nvke-two-hosts.yaml.tmpl` here, because management bundles include them. They are described in the [provider examples](https://github.com/VXAnvil/cluster-api-provider-vxnip/tree/main/examples).

Start with the [NVKE setup guide](../docs/nvke-quickstart.md). Build the Docker image using the [verified image workflow](../docs/operations.md#build-a-reproducible-control-plane-image).

Replace the example addresses with routable addresses and non-overlapping networks. Keep hostnames and machine IDs unique.
