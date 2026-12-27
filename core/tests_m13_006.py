"""M13-006 focused tests: the fresh-book owner guide, its help anchor and the
manuals' operator guidance for the first Books backup.

Docs-and-help scope only (M13_TICKETS.md 006 · "distinct empty-book owner guide,
searchable help, both manuals, release checklist and recovery tests";
ONBOARDING_ROADMAP.md §Exit evidence; DEC-ONBOARD-001, 002, 004, 008, 009). No
new application behavior is claimed here: M13-001 to M13-005 already implement
the seven-step flow, the operator-only first backup and the personalized finish.
These checks keep the artifacts that guide an owner through that flow accurate
and mutually consistent:

- the user manual carries a searchable Setup section for a fresh book, distinct
  from the disposable practice demo (DEC-ONBOARD-001);
- the wizard's help sidebar resolves to that section, and every screen's topic
  still resolves to a real manual section;
- both manuals and the offline Books.html copy carry the same text, including
  the exact Ubuntu native private first-backup commands and their verification;
- backup, off-host copy, restore and certificate keys stay four distinct things
  in the manuals, the walkthrough and the Overview reminder's own wording;
- the walkthrough separates the fresh empty book from the practice book, covers
  phone, keyboard, session expiry, a rejected second pairing, an interrupted
  save and a separate restoration rehearsal, and claims no production approval;
- the release checklist offers both exercises and records neither as passed.

Synthetic isolated data only (AGENTS.md / INFRA-001): one invented owner and
book per test, in the runner's private data directory. Nothing here reads or
writes a real book, and no test runs a server command.
"""
import re
from pathlib import Path

from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .help_views import MANUALS, manual_sections
from .models import BookSetup, BookSetupStep, Business
from .templatetags.page_help import PAGES

ROOT = Path(__file__).resolve().parents[1]
USER_MANUAL = (MANUALS / "User.md").read_text(encoding="utf-8")
ADMIN_MANUAL = (MANUALS / "Administrator.md").read_text(encoding="utf-8")
OFFLINE = (MANUALS / "Books.html").read_text(encoding="utf-8")
WALKTHROUGH = (ROOT / "M13_OWNER_WALKTHROUGH.md").read_text(encoding="utf-8")
CHECKLIST = (ROOT / "M9_RELEASE_CHECKLIST.md").read_text(encoding="utf-8")
INVENTORY = (MANUALS.parent / "m9" / "inventory.md").read_text(encoding="utf-8")

# The operator's command, exactly as both manuals and the walkthrough state it.
FIRST_BACKUP_COMMAND = ('/usr/bin/python3.14 -I -B -S /opt/books/server.py '
                        'first-backup "$stage"')
STATUS_COMMAND = ('sudo -u books /usr/bin/python3.14 -I -B -S '
                  '/opt/books/server.py status')


def _manual_html():
    return render_to_string("core/_manuals.html", {"sections": manual_sections()})


def _flat(text):
    """Prose is wrapped for reading; compare it without the line breaks."""
    return " ".join(text.split())


WALKTHROUGH_PROSE = _flat(WALKTHROUGH)
CHECKLIST_PROSE = _flat(CHECKLIST)


class ManualSetupSectionTests(TestCase):
    """DEC-ONBOARD-001: a fresh-book guide, searchable, separate from practice."""

    def sections(self):
        return manual_sections()

    def test_setup_section_exists_once_in_the_user_manual(self):
        sections = [s for s in self.sections() if s["anchor"] == "setup"]
        self.assertEqual(len(sections), 1)
        self.assertEqual(sections[0]["audience"], "User")
        self.assertTrue(sections[0]["title"].startswith("Setup · "))
        self.assertIn("## Setup · Set up a new book from scratch", USER_MANUAL)

    def test_every_manual_anchor_is_unique(self):
        anchors = [s["anchor"] for s in self.sections()]
        self.assertEqual(len(anchors), len(set(anchors)))

    def test_the_guide_section_is_searchable_by_what_an_owner_types(self):
        html = _manual_html().lower()
        for phrase in ("set up a new book from scratch", "guided setup — resume any time",
                       "resume setup", "migration reminder", "first backup reminder",
                       "skip for now", "i want to start billing now", "explore books first"):
            self.assertIn(phrase, html)

    def test_the_fresh_guide_is_distinguished_from_the_practice_book(self):
        section = next(s for s in self.sections() if s["anchor"] == "setup")
        body = " ".join(block for _, block in section["blocks"])
        self.assertIn("It is not the practice book.", body)
        self.assertIn("invented records", body)

    def test_the_guide_text_keeps_the_honesty_boundaries(self):
        section = next(s for s in self.sections() if s["anchor"] == "setup")
        body = " ".join(block for _, block in section["blocks"])
        # Backup is local, proves no restore, and is not the certificate package.
        self.assertIn("Keep a separate off-site copy, test a restore", body)
        self.assertIn("certificate recovery package", body)
        # Nothing in the guide posts, confirms or reserves.
        self.assertIn("never confirms a work week for you, never posts money", body)
        self.assertIn("not a reserved number", body)
        # Finishing certifies nothing.
        self.assertIn("Completing setup does not certify any of them", body)


class GuideHelpAnchorTests(TestCase):
    """The wizard's sidebar resolves to the section M13-006 added for it."""

    def setUp(self):
        self.owner = get_user_model().objects.create_user("guide-owner", password="guide-holder-7")
        self.business = Business.objects.create(name="Fresh walkthrough book")
        self.client.force_login(self.owner)

    def test_book_setup_uses_the_setup_topic(self):
        guide = PAGES["book_setup"]
        self.assertEqual(guide["anchor"], "setup")
        self.assertEqual(guide["title"], "Guided book setup")
        # The operator-only boundary is stated in the sidebar itself.
        self.assertIn("operator-only", guide["advice"])

    def test_every_screen_topic_resolves_to_a_manual_section(self):
        anchors = {section["anchor"] for section in manual_sections()}
        for route, guide in PAGES.items():
            self.assertIn(guide["anchor"], anchors, route)

    def test_the_wizard_sidebar_links_to_the_setup_section(self):
        BookSetup.objects.create(business=self.business, stage=BookSetup.STAGE_IN_PROGRESS)
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, 'id="week-help"', count=1)
        self.assertContains(page, '/help/#setup')
        self.assertContains(page, "Guided book setup")
        self.assertNotContains(page, 'type="password"')

    def test_inventory_records_the_setup_topic(self):
        self.assertIn("book_setup | `/setup/books/` | screen | setup | render", INVENTORY)
        for name in ("book_setup.html", "book_setup_account.html", "book_setup_customer.html",
                     "book_setup_finish.html", "book_setup_week.html"):
            self.assertIn(f"templates/core/{name} | ", INVENTORY)
        self.assertIn("templates/core/book_setup_finish.html | screen | setup", INVENTORY)


class FirstBackupOperatorGuidanceTests(TestCase):
    """M13_TICKETS.md 006 and DEC-ONBOARD-008: the operator's commands and their
    limits are written down exactly once, in the administrator manual."""

    def test_the_administrator_manual_carries_the_native_private_procedure(self):
        self.assertIn("## First backup · Take the guided setup's first Books backup",
                      ADMIN_MANUAL)
        # The daily Backup section points a reader to it, because the Overview
        # reminder and the wizard link to #first.
        self.assertIn("use the First backup section below", ADMIN_MANUAL)

    def test_the_exact_commands_are_given(self):
        self.assertIn(STATUS_COMMAND, ADMIN_MANUAL)
        self.assertIn("install -d -m 700 -o books /var/lib/books-staging", ADMIN_MANUAL)
        self.assertIn(FIRST_BACKUP_COMMAND, ADMIN_MANUAL)
        self.assertIn("umask 077", ADMIN_MANUAL)
        self.assertIn("stage=/var/lib/books-staging/$(date +%Y%m%d-%H%M%S)", ADMIN_MANUAL)
        self.assertIn("Ubuntu 26.04", ADMIN_MANUAL)

    def test_the_verification_is_named(self):
        self.assertIn("Expect storage book, maintenance open, ledger match and "
                      "schema_compatible true", ADMIN_MANUAL)
        self.assertIn("On the first successful run for this guided book, expect verified true, recorded true", ADMIN_MANUAL)
        self.assertIn("saved_after_skip", ADMIN_MANUAL)
        self.assertIn("already_recorded", ADMIN_MANUAL)
        self.assertIn("PRAGMA integrity_check", ADMIN_MANUAL)
        self.assertIn("PRAGMA foreign_key_check", ADMIN_MANUAL)
        self.assertIn("sudo -u books sha256sum STAGE/db.sqlite3", ADMIN_MANUAL)
        self.assertIn("Overview no longer shows the First backup reminder", ADMIN_MANUAL)

    def test_backup_offsite_restore_and_keys_stay_four_things(self):
        section = next(s for s in manual_sections() if s["anchor"] == "first")
        body = " ".join(block for _, block in section["blocks"])
        self.assertIn("local copy on the same server, not an off-host copy", body)
        self.assertIn("restic", body)
        self.assertIn("the Restore and Proxmox sections for a tested restore, "
                      "which this command does not perform", body)
        self.assertIn("not the installation's certificate authority under "
                      "/var/lib/books-ca", body)
        self.assertIn("export and check that separate recovery package under Certificates", body)
        self.assertIn("A recorded first-backup marker says Books recorded this "
                      "local copy — nothing more.", body)

    def test_the_command_is_only_for_an_open_matched_book(self):
        section = next(s for s in manual_sections() if s["anchor"] == "first")
        body = " ".join(block for _, block in section["blocks"])
        self.assertIn("While a maintenance hold is recorded it refuses", body)
        self.assertIn("no browser action can take a backup or mark one complete", body)
        self.assertIn("refuses a destination inside the book data", body)

    def test_the_offline_copy_carries_the_same_text(self):
        html = _manual_html()
        self.assertIn(html, OFFLINE)
        self.assertIn('id="setup"', OFFLINE)
        self.assertIn('id="first"', OFFLINE)
        self.assertIn(FIRST_BACKUP_COMMAND.replace('"', "&quot;"), OFFLINE)
        self.assertIn("Take the guided setup&#x27;s first Books backup", OFFLINE)


class OwnerWalkthroughTests(TestCase):
    """M13_TICKETS.md 006 acceptance examples, as an owner-run guide."""

    def test_it_is_a_fresh_book_guide_and_is_marked_open(self):
        self.assertIn("# M13 · Fresh book owner walkthrough · open", WALKTHROUGH)
        self.assertIn("one empty synthetic book", WALKTHROUGH)
        self.assertIn("fresh browser profile", WALKTHROUGH)

    def test_the_fresh_path_is_separated_from_the_practice_book(self):
        self.assertIn("Try a week of billing", WALKTHROUGH)
        self.assertIn("scripts/demo_books.py", WALKTHROUGH)
        self.assertIn("Do not run this walkthrough inside the practice book", WALKTHROUGH)
        self.assertIn("never shows this book's records", WALKTHROUGH)

    def test_the_ticket_acceptance_examples_are_covered(self):
        for heading in ("Part B · The seven steps", "Part C · Phone and keyboard",
                        "Part D · Session expiry", "Part E · Interrupted setup",
                        "Part F · Finish and the reminders that stay",
                        "Part G · First Books backup · operator commands",
                        "Part H · Restoration rehearsal · separate"):
            self.assertIn(heading, WALKTHROUGH)
        self.assertIn("Second pairing denial", WALKTHROUGH)
        self.assertIn("This page is out of date", WALKTHROUGH)
        self.assertIn("developer console is not part of either path", WALKTHROUGH)

    def test_it_names_the_no_console_boundary_for_the_owner(self):
        self.assertIn("The owner path uses only the browser", WALKTHROUGH)
        self.assertIn("A developer console is not part of either path", WALKTHROUGH)

    def test_it_repeats_the_operator_commands_and_the_four_protections(self):
        self.assertIn(STATUS_COMMAND, WALKTHROUGH)
        self.assertIn(FIRST_BACKUP_COMMAND, WALKTHROUGH)
        self.assertIn("PRAGMA integrity_check", WALKTHROUGH)
        self.assertIn("sha256sum", WALKTHROUGH)
        for name in ("**Books backup**", "**Off-site copy**", "**Restore**", "**Keys**"):
            self.assertIn(name, WALKTHROUGH)
        self.assertIn("performs no restore and proves none", WALKTHROUGH)
        self.assertIn("/var/lib/books-ca", WALKTHROUGH)

    def test_billing_before_migration_is_part_of_the_run(self):
        self.assertIn("Billing before migration", WALKTHROUGH_PROSE)
        self.assertIn("leaves the issued PDF unchanged", WALKTHROUGH_PROSE)
        self.assertIn("creates no duplicate billing", WALKTHROUGH_PROSE)
        self.assertIn("the migration reminder and the incomplete coverage notices",
                      WALKTHROUGH_PROSE)

    def test_it_claims_nothing_about_production_or_acceptance(self):
        lower = WALKTHROUGH_PROSE.lower()
        for claim in ("production approved", "production ready", "production-ready",
                      "certified for production", "ready for production", "accepted 20"):
            self.assertNotIn(claim, lower)
        self.assertIn("nothing here is an owner acceptance", lower)
        self.assertIn("institution-compatibility claim", lower)
        self.assertIn("results, timings and screenshots belong to the execution record", lower)
        self.assertIn("record each part as pass, fail, blocked or deferred in the "
                      "execution record", lower)

    def test_it_points_at_both_manuals_and_the_checklist(self):
        self.assertIn("docs/manuals/User.md", WALKTHROUGH)
        self.assertIn("docs/manuals/Administrator.md", WALKTHROUGH)
        self.assertIn("M9_RELEASE_CHECKLIST.md", WALKTHROUGH)
        self.assertIn("administrator manual's First backup section", WALKTHROUGH_PROSE)
        self.assertIn("core.tests_m13_006", WALKTHROUGH)


class ReleaseChecklistTests(TestCase):
    """ONBOARDING_ROADMAP.md §Exit evidence: offer both exercises, pass neither."""

    def test_the_checklist_offers_the_fresh_book_walkthrough(self):
        self.assertIn("Guided fresh-book walkthrough", CHECKLIST)
        self.assertIn("M13_OWNER_WALKTHROUGH.md", CHECKLIST)
        self.assertIn("one empty synthetic book", CHECKLIST)

    def test_the_two_exercises_are_kept_apart(self):
        self.assertIn("Distinct from the practice package rehearsal below", CHECKLIST)
        self.assertIn("different exercises and neither substitutes for the other",
                      CHECKLIST_PROSE)
        self.assertIn("no demo data", CHECKLIST_PROSE)

    def test_neither_walkthrough_is_recorded_as_passed(self):
        rows = [line for line in CHECKLIST.splitlines() if "walkthrough" in line.lower()]
        fresh = [line for line in rows if "M13_OWNER_WALKTHROUGH.md" in line]
        self.assertEqual(len(fresh), 1)
        self.assertIn("| BLOCKED |", fresh[0])
        self.assertNotIn("| PASS |", fresh[0])


class BackupReminderHonestyTests(TestCase):
    """The screen the owner actually sees keeps the same limits the manuals state.
    Read-only: this re-checks M13-005's existing wording, not new behavior."""

    def setUp(self):
        owner = get_user_model().objects.create_user("reminder-owner", password="reminder-holder-7")
        self.business = Business.objects.create(name="Reminder book")
        self.client.force_login(owner)

    def _completed_with_skipped_backup(self):
        setup = BookSetup.objects.create(business=self.business,
                                         stage=BookSetup.STAGE_COMPLETED,
                                         completed_at=timezone.now())
        BookSetupStep.objects.create(setup=setup, key="first_backup",
                                     status=BookSetupStep.STATUS_SKIPPED,
                                     data={"skipped": True})
        return setup

    def test_the_overview_reminder_states_what_a_books_backup_is_not(self):
        self._completed_with_skipped_backup()
        page = self.client.get(reverse("home"))
        self.assertContains(page, "First backup reminder")
        self.assertContains(page, "not an off-site copy, and it proves no restore")
        self.assertContains(page, "/help/#first")

    def test_no_setup_screen_promises_a_restore_or_a_key_export(self):
        self._completed_with_skipped_backup()
        for route in ("home", "book_setup"):
            text = self.client.get(reverse(route)).content.decode("utf-8").lower()
            for promise in ("restore tested", "keys exported", "backup completed for you",
                            "off-site copy was made"):
                self.assertNotIn(promise, text, route)

    def test_setup_completion_text_never_certifies_coverage_or_recovery(self):
        setup = self._completed_with_skipped_backup()
        setup.refresh_from_db()
        self.assertEqual(setup.stage, BookSetup.STAGE_COMPLETED)
        page = self.client.get(reverse("book_setup"))
        self.assertContains(page, "Setup complete")
        text = page.content.decode("utf-8").lower()
        self.assertNotIn("recovery ready", text)
        self.assertNotIn("coverage complete", text)


class ManualIntegrityTests(TestCase):
    """The manual parser's own rules still hold after the two new sections."""

    def test_section_anchors_are_plain_words_and_render_once(self):
        html = _manual_html()
        for section in manual_sections():
            anchor = section["anchor"]
            self.assertTrue(anchor.isalpha(), anchor)
            self.assertEqual(html.count(f'id="{anchor}"'), 1)
            self.assertIn(f'href="#{anchor}"', html)

    def test_the_new_sections_keep_the_existing_search_targets(self):
        html = _manual_html()
        lower = html.lower()
        for phrase in ("where did my hours go", "wrong receipt", "paid twice",
                       "needs recheck", "forgot password", "restore backup"):
            self.assertIn(phrase, lower)
        for command in ("pct enter NEW_ID", "network review-restore",
                        "books verify-backup", "sessions_invalidated", "pct shutdown NEW_ID"):
            self.assertIn(command, html)

    def test_no_manual_section_leaks_a_real_path_or_credential(self):
        # Synthetic operator examples only: the manuals name standard install
        # locations, never a private book path outside them or a secret.
        combined = USER_MANUAL + ADMIN_MANUAL + WALKTHROUGH
        self.assertNotIn("DJANGO_SECRET_KEY=", combined)
        self.assertNotIn("OWNER_PASSWORD=", combined.replace("export OWNER_PASSWORD", ""))
        for name in re.findall(r"/home/[\w.-]+", combined):
            self.fail(f"Manual names a personal home path: {name}")
