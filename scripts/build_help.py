"""Build a standalone, local HTML copy of both manuals, without opening a book."""
from pathlib import Path
import sys

from django.template import Context, Engine

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from core.help_views import manual_sections


if __name__ == "__main__":
    template = Engine(dirs=[root / "templates"]).get_template("core/_manuals.html")
    html = template.render(Context({"sections": manual_sections()}, use_l10n=False))
    target = root / "docs/manuals/Books.html"
    target.write_text(
        '<!doctype html><html lang="en"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<title>Books manuals</title><main>' + html + '</main></html>\n',
        encoding="utf-8",
    )
    print(target)
