#!/usr/bin/env python
"""Django's command-line utility for administrative tasks."""
import os
import sys


def main():
    """Run administrative tasks."""
    # Keep ordinary developer test invocations on the shared Books runner.
    # Explicit Django options and stripped-down review bundles stay native.
    if sys.argv[1:2] == ["test"]:
        from pathlib import Path

        runner = Path(__file__).resolve().parent / "scripts" / "test_books.py"
        labels = [arg for arg in sys.argv[2:] if arg not in ("--noinput", "--no-input")]
        if runner.is_file() and all(
            all(part.isidentifier() for part in label.split(".")) for label in labels
        ):
            import runpy

            sys.argv = [str(runner), *labels]
            runpy.run_path(str(runner), run_name="__main__")
            return

    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    try:
        from django.core.management import execute_from_command_line
    except ImportError as exc:
        raise ImportError(
            "Couldn't import Django. Are you sure it's installed and "
            "available on your PYTHONPATH environment variable? Did you "
            "forget to activate a virtual environment?"
        ) from exc
    execute_from_command_line(sys.argv)


if __name__ == "__main__":
    main()
