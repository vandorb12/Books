"""Create the single owner account (no public signup).

Usage:
    Windows PowerShell:
        $env:OWNER_PASSWORD = "<strong-password>"
        python manage.py create_owner --username owner
    Linux/macOS (bash):
        OWNER_PASSWORD="<strong-password>" python manage.py create_owner --username owner

Launch limits (DEC-SEC-001, M1 review F-4):
- Exactly **one** owner account: if any user already exists, creating a
  different username is refused. Re-running for the existing username is a
  no-op that reports the account already exists.
- The supplied password is validated against the project's password policy
  (``AUTH_PASSWORD_VALIDATORS``) before use.
- The password is read from the OWNER_PASSWORD environment variable (never
  from argv, to avoid shell history exposure).
"""

import os

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.contrib.auth.password_validation import validate_password


class Command(BaseCommand):
    help = "Create or verify the single owner account (one owner at launch, DEC-SEC-001)."

    def add_arguments(self, parser):
        parser.add_argument("--username", default="owner")
        parser.add_argument("--email", default="")

    def handle(self, *args, **options):
        User = get_user_model()
        username = options["username"]

        if User.objects.filter(username=username).exists():
            self.stdout.write(
                self.style.WARNING(
                    f"Owner account '{username}' already exists; no changes made."
                )
            )
            return

        if User.objects.exists():
            raise CommandError(
                "An account already exists. v1 launches with exactly one owner "
                "account (DEC-SEC-001); refusing to create a second one. "
                f"Existing username: '{User.objects.first().username}'."
            )

        password = os.environ.get("OWNER_PASSWORD", "")
        if not password:
            raise CommandError(
                "Set the OWNER_PASSWORD environment variable before creating "
                "the owner account (never pass the password on the command "
                "line)."
            )

        try:
            validate_password(password)
        except ValidationError as exc:
            details = "; ".join(exc.messages)
            raise CommandError(
                f"OWNER_PASSWORD rejected by the project password policy: {details}"
            )

        user = User.objects.create_user(
            username=username,
            email=options["email"],
            password=password,
        )
        self.stdout.write(self.style.SUCCESS(f"Created owner account '{user.username}'."))
