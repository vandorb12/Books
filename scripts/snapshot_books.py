"""Copy a quiescent Books data root into a NEW private staging directory.

The verified-copy primitives are the ones the packaged recovery copy uses
(deploy/native/recovery.py, M12-003): the SQLite online backup API, the
integrity, foreign-key and migration checks, link refusal and per-file hash
comparison. This helper keeps its own narrow job — quiescent local staging for
the daily off-host backup — and writes no settings part and no hold. The
maintenance-flow copy, with its manifest, settings part and rehearsal hold, is
`server.py backup`.
"""
import argparse
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1] / "deploy" / "native"))
try:
    import recovery  # noqa: E402  (stdlib only)
except ImportError:  # the helper travels with the matching release tree
    sys.exit("Install scripts/snapshot_books.py with its matching release tree "
             "(deploy/native/recovery.py).")

check_database = recovery.check_database
snapshot = recovery.copy_staging


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("target", type=Path)
    parser.add_argument("--writers-stopped", action="store_true", required=True)
    args = parser.parse_args()
    try:
        snapshot(args.source, args.target)
    except recovery.RecoveryError as problem:
        print("Snapshot refused: " + str(problem), file=sys.stderr)
        raise SystemExit(1)
    print("Local snapshot complete. Verify off-host backup and restore separately.")
