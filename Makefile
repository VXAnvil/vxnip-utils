SHELL := /bin/bash
.SHELLFLAGS := -eu -o pipefail -c
PYTHON ?= python3
BIN := $(CURDIR)/.ci-bin
export PATH := $(BIN):$(PATH)
# Files this repo owns: tracked or new, never the ignored provider copies.
OWN_FILES = git ls-files -z --cached --others --exclude-standard
GENERATED := install-node.sh install-node.sh.sha256 install-manager.sh install-manager.sh.sha256 uninstall.sh uninstall.sh.sha256

.PHONY: provider tools lint test build verify-generated

# Copy the pinned provider files into this tree.
provider:
	bash scripts/fetch-provider.sh

tools:
	$(PYTHON) .github/scripts/install-ci-tools.py

lint:
	"$(BIN)/actionlint" -shellcheck="$(BIN)/shellcheck"
	$(OWN_FILES) '*.sh' | xargs -0 "$(BIN)/shellcheck" -S error
	@set -euo pipefail; while IFS= read -r -d '' file; do bash -n "$$file"; done < <($(OWN_FILES) '*.sh')
	$(OWN_FILES) '*.py' | xargs -0 $(PYTHON) -c 'import ast, sys; from pathlib import Path; [ast.parse(Path(p).read_text(), filename=p) for p in sys.argv[1:]]'

test:
	bash scripts/fetch-provider.sh --check
	$(PYTHON) scripts/test_provider_contract.py
	$(PYTHON) scripts/test_node_install.py
	$(PYTHON) scripts/test_idle_helper_upgrade.py
	$(PYTHON) scripts/test_node_installer_pin.py
	$(PYTHON) scripts/test_node_gpu.py
	$(PYTHON) scripts/test_installer_progress.py
	$(PYTHON) scripts/test_manager_install.py
	$(PYTHON) scripts/test_manager_image_resume.py
	$(PYTHON) scripts/test_runtime_cache_reuse.py
	$(PYTHON) scripts/test_manager_remove.py
	$(PYTHON) scripts/test_retirement_reinstall.py
	$(PYTHON) scripts/test_prepared_reinstall.py
	$(PYTHON) scripts/test_mixed_network.py
	$(PYTHON) scripts/test_manager_address_recovery.py
	$(PYTHON) scripts/test_ovn_local_gateway.py
	$(PYTHON) scripts/test_manager_network_remove.py
	$(PYTHON) scripts/test_identity_recovery.py
	$(PYTHON) scripts/test_vxnip_network.py
	$(PYTHON) scripts/test_management_bundle.py
	$(PYTHON) scripts/test_cluster_bootstrap.py
	$(PYTHON) scripts/test_cluster_gpu.py
	$(PYTHON) scripts/test_cluster_egress.py
	$(PYTHON) scripts/test_ovn_portmap.py
	$(PYTHON) scripts/test_cluster_hostport.py
	$(PYTHON) -m unittest discover -s .github/tests -p 'test_*.py' -v

# Package the skill and node installer from this checkout; outputs stay in .ci-output.
build:
	bash scripts/fetch-provider.sh --check
	mkdir -p .ci-output
	@set -euo pipefail; output=$$(mktemp -d .ci-output/build.XXXXXX); \
	  $(PYTHON) scripts/package-cluster-skill.py "$$output/vxnip-cluster.zip"; \
	  $(PYTHON) scripts/package-node-installer.py "$$output/node-installer.tar.gz"; \
	  echo "Packaged the skill and node installer in $$output"

# The committed one-command installers must match their sources and the pinned provider files.
verify-generated:
	bash scripts/fetch-provider.sh --check
	$(PYTHON) scripts/build-node-install-script.py
	$(PYTHON) scripts/build-manager-install-script.py
	git diff --exit-code -- $(GENERATED)
