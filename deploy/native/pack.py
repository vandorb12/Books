"""Collect the private installer kit and operator notes, excluding generated profiles."""
import argparse
import hashlib
import json
from pathlib import Path
from zipfile import ZipFile, ZIP_STORED

root = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--kit", type=Path, default=root / "dist/native-26.04")
parser.add_argument("--out", type=Path, default=root / "dist/Books-0.1-Ubuntu-26.04-amd64.zip")
args = parser.parse_args()
kit = args.kit
builder = (kit / "Prepare Books.html").read_text(encoding="utf8")
out = args.out
manifest = json.loads((kit / "manifest.json").read_text(encoding="utf8"))
if manifest.get("target", {}).get("os") != "26.04":
    raise ValueError("Use the Ubuntu 26.04 native kit")
parts = ["Books-Ubuntu-26.04.payload"]
if "lxc" in manifest["target"]["formats"]:
    parts.append("Books-LXC-26.04.payload")
digests = {item["name"]: item["sha256"] for item in manifest["artifacts"]}
for name in parts + ["Prepare Books.html"]:
    with (kit / name).open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != digests[name] or (name in parts and digest not in builder):
            raise ValueError(f"Wrong kit member: {name}")
with ZipFile(out, "x", compression=ZIP_STORED) as archive:
    for name in parts + ["Prepare Books.html", "manifest.json"]:
        archive.write(kit / name, "Books/" + name)
    if "Books-LXC-26.04.payload" in parts:
        archive.write(root / "scripts/prepare_lab_lxc.py", "Books/prepare_lab_lxc.py")
    for name in ("README.md", "M13_OWNER_WALKTHROUGH.md", "M9_RELEASE_CHECKLIST.md",
                 "LICENSE", "CONTRIBUTING.md", "CONTRIBUTOR_TERMS.md", "LICENSES/Apache-2.0.txt",
                 "SECURITY.md", "NOTICE.md", "deploy/native/DEPENDENCIES.md",
                 "deploy/native/requirements-linux-amd64-py314.lock", "docs/manuals/Books.html",
                 "docs/manuals/User.md", "docs/manuals/Administrator.md", "REMINDERS.md",
                 "scripts/snapshot_books.py", "deploy/native/recovery.py",
                 "deploy/native/installation.py", "deploy/native/maintenance.py"):
        archive.write(root / name, "Books/" + name)
    guide = (root / "NATIVE_INSTALL.md").read_text(encoding="utf8")
    archive.writestr("Books/NATIVE_INSTALL.md", guide.replace("dist/native/Prepare", "Prepare"))
with ZipFile(out) as archive:
    if archive.testzip():
        raise RuntimeError("Kit integrity check failed")
with out.open("rb") as stream:
    print(out.name, hashlib.file_digest(stream, "sha256").hexdigest())
