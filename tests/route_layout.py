"""Route registration regression checks; no database or provider calls needed."""
import unittest

from app import app


class RouteLayoutTests(unittest.TestCase):
    def test_routes(self):
        expected = {
            "home": ("/", "GET", "app.auth"),
            "login": ("/staff/sessions", "POST", "app.auth"),
            "logout": ("/staff/sessions/logout", "POST", "app.auth"),
            "chat_login": ("/chat/sessions", "POST", "app.chat"),
            "enter_form": ("/chat/enter", "POST", "app.chat"),
            "chat_page": ("/chat", "GET", "app.chat"),
            "inquiry_page": ("/inquiry", "GET", "app.chat"),
            "open_inquiry": ("/inquiry/open", "POST", "app.chat"),
            "queue_page": ("/portal", "GET", "app.portal"),
            "detail_page": ("/portal/<uuid:case_id>", "GET", "app.portal"),
            "desk_updates": ("/portal/updates", "GET", "app.portal"),
            "cases.messages": ("/cases/<uuid:case_id>/messages", "GET", "app.chat"),
            "health": ("/health", "GET", "app"),
        }
        for endpoint, (path, method, module) in expected.items():
            with self.subTest(endpoint=endpoint):
                rule, = app.url_map.iter_rules(endpoint)
                self.assertEqual(rule.rule, path)
                self.assertIn(method, rule.methods)
                self.assertEqual(app.view_functions[endpoint].__module__, module)
        rule, = app.url_map.iter_rules("cases.messages")
        self.assertIn("POST", rule.methods)

    def test_cli(self):
        for name in ("init-admin", "migrate-desk", "seed-demo", "demo-entry", "purge", "maintain"):
            self.assertIn(name, app.cli.commands)


if __name__ == "__main__":
    unittest.main()
