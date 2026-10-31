"""Test the deployment wiring of the activity webhook: its secret reaches the
container as a Compose secret, and nothing that belongs on the server is in Git."""

import re
import unittest
from typing import Any

from tests.test_compose_isolation import SCRIPT, ComposeLoader

SECRET = "zulip__activity_webhook_auth"


def load(name: str) -> dict[str, Any]:
    loader = ComposeLoader((SCRIPT.parent / name).read_text())
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


class ActivityWebhookSettingsTest(unittest.TestCase):
    def test_the_auth_header_is_a_compose_secret_read_from_the_server_secrets_directory(
        self,
    ) -> None:
        self.assertIn(SECRET, load("compose.yaml")["services"]["zulip"]["secrets"])
        self.assertEqual(
            load("compose.override.yaml")["secrets"][SECRET],
            {"file": "/etc/grow-team/secrets/ari-webhook-auth"},
        )

    def test_the_setting_points_at_the_mounted_secret(self) -> None:
        environment = load("compose.override.yaml")["services"]["zulip"]["environment"]

        self.assertEqual(
            environment["SETTING_SANJI_ACTIVITY_WEBHOOK_AUTH_FILE"], f"/run/secrets/{SECRET}"
        )

    def test_the_feature_stays_off_until_the_server_sets_the_user_and_the_url(self) -> None:
        environment = load("compose.override.yaml")["services"]["zulip"]["environment"]

        self.assertNotIn("SETTING_SANJI_ACTIVITY_WEBHOOK_USER_ID", environment)
        self.assertNotIn("SETTING_SANJI_ACTIVITY_WEBHOOK_URL", environment)
        example = (SCRIPT.parent / "zulip-settings.env.example").read_text()
        for name in ("USER_ID", "URL"):
            self.assertRegex(example, rf"(?m)^# SETTING_SANJI_ACTIVITY_WEBHOOK_{name}=")
            self.assertNotRegex(example, rf"(?m)^SETTING_SANJI_ACTIVITY_WEBHOOK_{name}=")

    def test_no_real_endpoint_or_token_is_in_the_deployment_files(self) -> None:
        for name in ("compose.yaml", "compose.override.yaml", "zulip-settings.env.example"):
            text = (SCRIPT.parent / name).read_text()
            with self.subTest(name=name):
                self.assertIsNone(re.search(r"crsr_|cursor\.sh|Bearer ", text))
