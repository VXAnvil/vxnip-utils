# Node installer validation — 2026-12-03

Three complete AMD64 installations ran sequentially in fresh LXD virtual machines on the ThinkPad test manager. Each used real upstream runtime downloads, Ubuntu dependencies, the isolated runtime and an HTTPS Agent gateway backed by the existing management Kubernetes API. Test invitations and credentials were isolated in a dedicated namespace. These machines registered as unallocated inventory; they were not assigned to the existing GTX workload cluster.

| Round | Environment | Verified behavior |
| --- | --- | --- |
| 1 | Ubuntu 24.04, ordinary user, real PTY, passworded sudo, piped entry | Invalid address and malformed code re-prompt; expired invitation can be replaced in the same process; complete install; repeated invocation keeps identity; stopped Agent restarts and produces a fresh heartbeat; revoked identity fails without reinstalling. |
| 2 | Ubuntu 22.04 | Incorrect manager certificate fingerprint is rejected before journal/dependency mutation; corrected invitation completes installation. |
| 3 | Ubuntu 24.04 | Installer killed after 35,651,584 runtime download bytes; no-argument rerun reads saved inputs and resumes partial download with the same credential; reboot recovers Agent with a new heartbeat; concurrent invocation is rejected without changing configuration. |

All three temporary VMs, their unallocated Hosts and node credentials were removed after verification. The existing ThinkPad/GTX workload nodes were preserved.

The first real interactive run exposed an actual regression: Python's `open('/dev/tty', 'r+')` requires a seekable buffered stream. The installer now detects the TTY with `os.open` and uses separate input/output streams. A real PTY regression test covers this path; argument-only tests had missed it.

Additional changes verified by targeted tests include read-only authenticated status checks (no inventory writes or task dispatch), address/invitation normalization, automatic saved-input reuse, complete corrupt partial-download recovery, reproducible bundle output, retaining a verified original bundle after a manager update, existing allocation protection and interruption guards for privileged preparation.

Local validation: 15 installer tests, 5 Agent tests, 67 bootstrap regression tests and `go test -p 2 ./...` passed. Kubernetes envtest fixtures were not installed locally, so envtest coverage is left to CI. ARM64 artifact selection and pinned checksums are covered; these three live installations used AMD64 hardware.
