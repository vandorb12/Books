# Source and dependencies

Original Books code and manuals use [AGPL-3.0-only](LICENSE). The
[Apache 2.0 text](LICENSES/Apache-2.0.txt) is included for the
[contributor terms](CONTRIBUTOR_TERMS.md). It is not a second license for Books.
The project plans to review the license on December 14, 2029. No license
change happens automatically.

Books was developed with AI assistance, including ChatGPT, Codex and
local models through OpenCode. Review code, calculations and recovery
procedures for your environment.

This source distribution includes dependency recipes. It does not include
Python wheels, an operating system image or a prepared server. See
[Python dependencies](requirements.txt), the
[native dependency inventory](deploy/native/DEPENDENCIES.md) and the
[Ubuntu 26.04 lock](deploy/native/requirements-linux-amd64-py314.lock).
The inventory describes a builder environment. Verify notices and source
availability again for any binaries you distribute.

When deploying, preserve the exact source revision, local changes, build
instructions and license. Make the matching source available to users.
Keep financial records, installation secrets and signing keys outside it.
