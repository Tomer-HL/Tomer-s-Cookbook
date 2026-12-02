"""Tests for the editor's login protection. Run:  python -m unittest discover -s tests -v"""
import importlib
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ["WERKZEUG_RUN_MAIN"] = "1"   # skip the startup `git pull` on import

ENV_KEYS = ("EDIT_PASSWORD", "RENDER", "RAILWAY_ENVIRONMENT", "SECRET_KEY")


def load_app(**env):
    """Import app.py fresh with the given environment (None removes a variable)."""
    for k in ENV_KEYS:
        os.environ.pop(k, None)
    for k, v in env.items():
        if v is not None:
            os.environ[k] = v
    import app as app_module
    return importlib.reload(app_module)


def tearDownModule():
    for k in ENV_KEYS:
        os.environ.pop(k, None)


class LoginProtection(unittest.TestCase):
    def test_local_without_password_stays_open(self):
        client = load_app().app.test_client()
        self.assertEqual(client.get("/admin").status_code, 200)

    def test_hosted_without_password_is_disabled(self):
        client = load_app(RENDER="true", SECRET_KEY="x").app.test_client()
        self.assertEqual(client.get("/admin").status_code, 503)
        self.assertEqual(client.post("/create", data={}).status_code, 503)

    def test_password_required_and_login_works(self):
        client = load_app(EDIT_PASSWORD="pw").app.test_client()
        r = client.get("/admin")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])
        self.assertIn(b"Wrong password", client.post("/login", data={"password": "nope"}).data)
        self.assertEqual(client.post("/login", data={"password": "pw"}).status_code, 302)
        self.assertEqual(client.get("/admin").status_code, 200)

    def test_empty_password_does_not_log_in(self):
        client = load_app(EDIT_PASSWORD="pw").app.test_client()
        self.assertEqual(client.post("/login", data={"password": ""}).status_code, 200)

    def test_next_must_be_a_local_path(self):
        client = load_app(EDIT_PASSWORD="pw").app.test_client()
        for bad in ("//evil.example", "https://evil.example", "/\\evil.example",
                    "/%09/evil.example", "/%0A/x", "/%0D/x", "/%00/x"):
            r = client.post("/login?next=" + bad, data={"password": "pw"})
            self.assertEqual(r.headers["Location"], "/admin", bad)
        r = client.post("/login?next=/edit/mains/Schnitzel", data={"password": "pw"})
        self.assertEqual(r.headers["Location"], "/edit/mains/Schnitzel")

    def test_too_many_wrong_passwords_are_throttled(self):
        mod = load_app(EDIT_PASSWORD="pw")
        client = mod.app.test_client()
        for _ in range(mod.MAX_ATTEMPTS):
            self.assertEqual(client.post("/login", data={"password": "bad"}).status_code, 200)
        self.assertEqual(client.post("/login", data={"password": "pw"}).status_code, 429)

    def test_edit_rejects_unknown_category_and_odd_names(self):
        client = load_app(EDIT_PASSWORD="pw").app.test_client()
        client.post("/login", data={"password": "pw"})
        self.assertEqual(client.get("/edit/nope/Schnitzel").status_code, 404)
        self.assertEqual(client.get("/edit/mains/..").status_code, 404)

    def test_hosted_without_secret_key_never_uses_the_public_default(self):
        mod = load_app(RENDER="true", EDIT_PASSWORD="pw")
        self.assertNotEqual(mod.app.secret_key, "dev-secret-change-me")
        self.assertTrue(mod.app.config["SESSION_COOKIE_SECURE"])


if __name__ == "__main__":
    unittest.main()
