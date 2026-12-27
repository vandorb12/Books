"""Native setup never creates a public account or modifies an existing book."""
import hashlib
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from core.models import Business


@override_settings(ROOT_URLCONF="config.native_urls",
                   BOOKS_PAIRING_HASH=hashlib.sha256(b"sample-code").hexdigest())
class NativeSetupTests(TestCase):
    def setUp(self):
        self.fields = {"code": "sample-code", "business": "Demo support",
                       "new_password1": "Sample456!Only-for-test",
                       "new_password2": "Sample456!Only-for-test"}

    def test_blank_book_then_closed(self):
        self.assertRedirects(self.client.get("/"), "/setup/")
        response = self.client.post("/setup/", self.fields)
        self.assertRedirects(response, "/accounts/login/")
        self.assertEqual(Business.objects.get().name, "Demo support")
        self.assertEqual(self.client.post("/setup/", self.fields).status_code, 404)
        self.assertEqual(self.client.get("/setup/").status_code, 404)
        self.assertEqual(get_user_model().objects.count(), 1)
        self.assertTrue(self.client.login(username="owner", password=self.fields["new_password1"]))
        self.assertEqual(self.client.get("/").status_code, 200)

    def test_wrong_code_weak_password_and_csrf(self):
        self.assertEqual(Client(enforce_csrf_checks=True).post("/setup/", self.fields).status_code, 403)
        for changes in ({"code": "incorrect"}, {"new_password2": "different"},
                        {"new_password1": "weak", "new_password2": "weak"}):
            response = self.client.post("/setup/", {**self.fields, **changes})
            self.assertEqual(response.status_code, 200)
            self.assertNotContains(response, self.fields["new_password1"])
            self.assertFalse(get_user_model().objects.exists())
            self.assertFalse(Business.objects.exists())

    def test_existing_business_blocks_pairing(self):
        Business.objects.create(name="Existing")
        self.assertEqual(self.client.post("/setup/", self.fields).status_code, 404)
        self.assertFalse(get_user_model().objects.exists())

    def test_creation_rolls_back_on_business_failure(self):
        with patch.object(Business.objects, "create", side_effect=RuntimeError("full disk")):
            with self.assertRaises(RuntimeError):
                self.client.post("/setup/", self.fields)
        self.assertFalse(get_user_model().objects.exists())

    def test_untrusted_proxy_cannot_open_setup(self):
        from config.native_wsgi import application
        with patch.dict("os.environ", BOOKS_PROXY_IP="10.0.0.3"):
            for address, scheme in [("10.0.0.4", "https"), ("10.0.0.3", "http")]:
                statuses = []
                application({"REMOTE_ADDR": address, "HTTP_X_FORWARDED_PROTO": scheme},
                            lambda status, headers: statuses.append(status))
                self.assertEqual(statuses, ["403 Forbidden"])
