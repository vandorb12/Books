"""Record Linux wheel fingerprints and upstream notices for the private build."""
from email.parser import BytesParser
from hashlib import sha256
from pathlib import Path
import sys
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
FALLBACK = {
    "arabic-reshaper": "MIT", "cssselect2": "BSD-3-Clause",
    "html5lib": "MIT", "python-bidi": "LGPL-3.0-or-later",
    "reportlab": "BSD-3-Clause", "sqlparse": "BSD-3-Clause",
    "tinycss2": "BSD-3-Clause", "webencodings": "BSD-3-Clause",
    "xhtml2pdf": "Apache-2.0", "aiosignal": "Apache-2.0",
    "multidict": "Apache-2.0",
}


def inventory(folder):
    rows = ["# Native Linux package inventory", "",
            "Ubuntu 24.04 · CPython 3.12 · x86-64. Review aid for the private build.",
            "License expressions use wheel metadata plus the upstream license files.",
            "Bundled native libraries, fonts and operating system packages need separate review.",
            "Each path is relative to /opt/books/vendor.", "",
            "Package | Version | Upstream terms | License file",
            "---|---|---|---"]
    lock = {}
    for wheel in sorted(folder.glob("*.whl"), key=lambda p: p.name.lower()):
        with ZipFile(wheel) as archive:
            metadata, = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
            info = BytesParser().parsebytes(archive.read(metadata))
            name, version = info["Name"], info["Version"]
            terms = info["License-Expression"] or FALLBACK.get(name.lower()) or info["License"]
            if not terms or len(terms) > 80:
                raise ValueError(name)
            licenses = sorted(n for n in archive.namelist() if ".dist-info/" in n and
                              Path(n).name.lower().startswith(("license", "copying", "notice")))
            if not licenses:
                raise ValueError(name)
            link = f"[{name}](https://pypi.org/project/{name}/{version}/)"
            rows.append(f"{link} | {version} | {terms} | " + ", ".join(f"`{f}`" for f in licenses))
            lock[name + "==" + version] = sha256(wheel.read_bytes()).hexdigest()
    if set(lock) != set((HERE / "requirements-linux-amd64.txt").read_text().splitlines()):
        raise ValueError("Wheel set does not match version inventory")
    (HERE / "requirements-linux-amd64.lock").write_text(
        "".join(f"{key} --hash=sha256:{lock[key]}\n" for key in sorted(lock)), encoding="utf-8")
    (HERE / "DEPENDENCIES.md").write_text("\n".join(rows) + "\n", encoding="utf-8")


if __name__ == "__main__":
    inventory(Path(sys.argv[1]))
