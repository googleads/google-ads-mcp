# Copyright 2026 Google LLC.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for MCP 2026 subscriptions/listen default and opt-in behavior."""

import importlib
import os
import unittest
from unittest.mock import patch

import fastmcp
from fastmcp.settings import Settings

import ads_mcp.coordinator as coord


class SubscriptionsListenConfigTest(unittest.TestCase):
    def test_coordinator_disables_subscriptions_listen_by_default(self):
        self.assertNotIn(
            "subscriptions/listen", coord.mcp._mcp_server._request_handlers
        )

        capabilities = coord.mcp._mcp_server.get_capabilities(
            protocol_version="2026-07-28"
        )
        self.assertFalse(capabilities.tools.list_changed)
        self.assertFalse(capabilities.resources.subscribe)
        self.assertFalse(capabilities.resources.list_changed)
        self.assertFalse(capabilities.prompts.list_changed)

    def test_default_context_fails_loudly_when_setting_missing(self):
        with patch.object(fastmcp, "settings", object()):
            with self.assertRaises(AttributeError):
                with coord._default_subscriptions_listen_disabled():
                    pass

    def test_default_context_disables_when_unset_and_restores_settings(self):
        env = {
            k: v
            for k, v in os.environ.items()
            if k != "FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN"
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings()
            self.assertTrue(settings.enable_subscriptions_listen)
            self.assertNotIn(
                "enable_subscriptions_listen", settings.model_fields_set
            )

            with patch.object(fastmcp, "settings", settings):
                with coord._default_subscriptions_listen_disabled():
                    self.assertFalse(settings.enable_subscriptions_listen)

            self.assertTrue(settings.enable_subscriptions_listen)
            self.assertNotIn(
                "enable_subscriptions_listen", settings.model_fields_set
            )

    def test_default_context_honors_env_var_opt_in(self):
        env = {
            k: v
            for k, v in os.environ.items()
            if k != "FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN"
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings()

        with patch.dict(
            os.environ, {"FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN": "true"}
        ):
            with patch.object(fastmcp, "settings", settings):
                with coord._default_subscriptions_listen_disabled():
                    self.assertTrue(settings.enable_subscriptions_listen)

            self.assertTrue(settings.enable_subscriptions_listen)
            self.assertNotIn(
                "enable_subscriptions_listen", settings.model_fields_set
            )

    def test_default_context_honors_env_var_false(self):
        env = {
            k: v
            for k, v in os.environ.items()
            if k != "FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN"
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings()

        with patch.dict(
            os.environ, {"FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN": "false"}
        ):
            with patch.object(fastmcp, "settings", settings):
                with coord._default_subscriptions_listen_disabled():
                    self.assertFalse(settings.enable_subscriptions_listen)

            self.assertTrue(settings.enable_subscriptions_listen)
            self.assertNotIn(
                "enable_subscriptions_listen", settings.model_fields_set
            )

    def test_default_context_honors_explicit_settings_value(self):
        settings = Settings()
        settings.enable_subscriptions_listen = True

        with patch.object(fastmcp, "settings", settings):
            with coord._default_subscriptions_listen_disabled():
                self.assertTrue(settings.enable_subscriptions_listen)

        self.assertTrue(settings.enable_subscriptions_listen)
        self.assertIn("enable_subscriptions_listen", settings.model_fields_set)

    def test_coordinator_reload_honors_fastmcp_env_var_opt_in(self):
        prev_value = fastmcp.settings.enable_subscriptions_listen
        was_set = (
            "enable_subscriptions_listen" in fastmcp.settings.model_fields_set
        )

        def _restore():
            fastmcp.settings.enable_subscriptions_listen = prev_value
            if not was_set:
                fastmcp.settings.model_fields_set.discard(
                    "enable_subscriptions_listen"
                )
            importlib.reload(coord)

        self.addCleanup(_restore)
        fastmcp.settings.model_fields_set.discard("enable_subscriptions_listen")
        with patch.dict(
            os.environ, {"FASTMCP_ENABLE_SUBSCRIPTIONS_LISTEN": "true"}
        ):
            importlib.reload(coord)
            self.assertIn(
                "subscriptions/listen", coord.mcp._mcp_server._request_handlers
            )
            capabilities = coord.mcp._mcp_server.get_capabilities(
                protocol_version="2026-07-28"
            )
            self.assertTrue(capabilities.tools.list_changed)


if __name__ == "__main__":
    unittest.main()
