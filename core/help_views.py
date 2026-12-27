"""Read-only help. Search runs entirely within the document."""
from pathlib import Path

from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe

MANUALS = Path(__file__).resolve().parents[1] / "docs" / "manuals"


def manual_sections():
    sections = []
    seen = set()
    for audience in ("User", "Administrator"):
        text = (MANUALS / f"{audience}.md").read_text(encoding="utf-8")
        for section in text.split("\n## ")[1:]:
            title, body = section.split("\n", 1)
            anchor = title.split()[0].lower()
            if anchor in seen or not anchor.isalpha():
                raise ValueError(f"Invalid or duplicate manual section: {anchor}")
            seen.add(anchor)
            blocks = []
            for block in body.strip("\n").split("\n\n"):
                code = block.startswith("    ")
                if code:
                    block = "\n".join(line.removeprefix("    ") for line in block.splitlines())
                blocks.append((code, block))
            sections.append(dict(audience=audience, anchor=anchor, title=title, blocks=blocks))
    return sections


@never_cache
@login_required
@require_safe
def help_center(request):
    return render(request, "core/help_center.html", {"sections": manual_sections()})
