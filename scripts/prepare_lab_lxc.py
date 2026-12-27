"""Create a single private 26.04 lab installer from a trusted, unpersonalized kit."""
import argparse
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import tarfile
import tempfile


PAYLOAD = "Books-LXC-26.04.payload"
TEMPLATE = "ubuntu-26.04-books-lab_1.0-1_amd64.tar.gz"
OVERRIDE = """[Unit]
ConditionPathExists=!/var/lib/books-init/installation.json

[Service]
ExecStart=
ExecStart=/usr/bin/python3.14 -I -B -S /opt/books/server.py new --lab-data
"""


def prefix(profile):
    """Serialize a tar prefix without end blocks, preserving the guest archive verbatim."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        def add(name, content=None, mode=0o755):
            entry = tarfile.TarInfo(name)
            entry.mode = mode
            if content is None:
                entry.type = tarfile.DIRTYPE
                tar.addfile(entry)
            else:
                payload = content.encode("utf-8")
                entry.size = len(payload)
                tar.addfile(entry, io.BytesIO(payload))

        add("etc")
        add("etc/books")
        add("etc/books/installation.json", json.dumps(profile), 0o644)
        add("var")
        add("var/lib")
        add("var/lib/books-network", mode=0o700)
        add("var/lib/books-network/fresh", profile["installation_id"], 0o600)
        add("etc/systemd/system/books-init.service.d")
        add("etc/systemd/system/books-init.service.d/lab.conf", OVERRIDE, 0o644)
        length = tar.offset
    return data.getvalue()[:length]


def prepare(kit, destination):
    manifest = json.loads((kit / "manifest.json").read_text(encoding="utf-8"))
    target = manifest.get("target", {})
    if target.get("os") != "26.04" or "lxc" not in target.get("formats", []):
        raise ValueError("Use the Ubuntu 26.04 kit with a Proxmox template.")
    artifact, = [item for item in manifest["artifacts"] if item["name"] == PAYLOAD]
    code = secrets.token_hex(20)
    profile = dict(mode="builtin", ipv6=True, policy="personal", release=manifest["release"],
                   pairing=hashlib.sha256(code.encode()).hexdigest(),
                   installation_id=secrets.token_hex(16), bootstrap=secrets.token_hex(16))
    with (kit / PAYLOAD).open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != artifact["sha256"]:
            raise ValueError("Template checksum mismatch. Use the matching kit.")
        source.seek(0)
        # Never publish a partial template, mix pairing codes or overwrite an existing lab.
        destination.mkdir(mode=0o700, exist_ok=False)
        with tempfile.TemporaryDirectory(dir=destination) as stage:
            out = Path(stage) / TEMPLATE
            with gzip.GzipFile(fileobj=source) as guest, gzip.open(out, "wb", compresslevel=2) as archive:
                archive.write(prefix(profile))
                shutil.copyfileobj(guest, archive, length=1024 * 1024)
            codefile = destination / "pairing-code.txt"
            with codefile.open("x", encoding="ascii") as fp:
                fp.write(code + "\n")
            out.rename(destination / TEMPLATE)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lab-data", action="store_true", required=True,
                        help="Request synthetic work on first initialization only.")
    parser.add_argument("--kit", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("destination", type=Path, help="New private directory outside the kit")
    args = parser.parse_args()
    os.umask(0o077)
    prepare(args.kit, args.destination)
    print("Upload only", TEMPLATE, "to private CT template storage. Keep pairing-code.txt private.")
