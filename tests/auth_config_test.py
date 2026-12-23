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

"""Unit tests for authentication configuration and storage setup."""

import asyncio
import importlib
import logging
import os
import pathlib
import shutil
import tempfile
import unittest
from unittest.mock import patch

from fastmcp.server.auth.providers.google import GoogleProvider
from key_value.aio.stores.filetree import FileTreeStore
from key_value.aio.stores.memory import MemoryStore
from key_value.aio.wrappers.encryption.fernet import FernetEncryptionWrapper
from mcp.server.auth.provider import RegistrationError
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull
from pydantic import AnyUrl

try:
    from key_value.aio.stores.redis import RedisStore

    HAS_REDIS = True
except ImportError:
    HAS_REDIS = False
    RedisStore = None

try:
    from key_value.aio.stores.firestore import (
        FirestoreStore,
        FirestoreV1KeySanitizationStrategy,
    )

    HAS_FIRESTORE = True
except ImportError:
    HAS_FIRESTORE = False
    FirestoreStore = None
    FirestoreV1KeySanitizationStrategy = None

from ads_mcp.auth_storage import create_client_storage
import ads_mcp.coordinator as coord


class TestAuthConfig(unittest.TestCase):
    """Tests create_client_storage and auth environment variable configurations."""

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.addCleanup(
            lambda: shutil.rmtree(self.temp_dir, ignore_errors=True)
        )

        # Clear relevant env vars
        self.env_keys = [
            "GOOGLE_ADS_MCP_STORAGE_TYPE",
            "GOOGLE_ADS_MCP_STORAGE_PATH",
            "GOOGLE_ADS_MCP_STORAGE_REDIS_URL",
            "GOOGLE_ADS_MCP_STORAGE_FIRESTORE_PROJECT",
            "GOOGLE_ADS_MCP_STORAGE_FIRESTORE_DATABASE",
            "GOOGLE_ADS_MCP_STORAGE_ENCRYPTION_KEY",
            "GOOGLE_ADS_MCP_STORAGE_DISABLE_ENCRYPTION",
            "GOOGLE_ADS_MCP_JWT_SIGNING_KEY",
            "GOOGLE_ADS_MCP_OAUTH_CLIENT_ID",
            "GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET",
            "GOOGLE_ADS_MCP_BASE_URL",
            "GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS",
        ]
        self.orig_env = {}
        for key in self.env_keys:
            if key in os.environ:
                self.orig_env[key] = os.environ.pop(key)

    def tearDown(self):
        for key in self.env_keys:
            os.environ.pop(key, None)
        for key, val in self.orig_env.items():
            os.environ[key] = val

    def test_create_client_storage_default_returns_none(self):
        """When no storage env vars or arguments are provided, returns None."""
        self.assertIsNone(create_client_storage())

    def test_create_client_storage_memory(self):
        """Tests creating a memory store."""
        os.environ["GOOGLE_ADS_MCP_STORAGE_TYPE"] = "memory"
        os.environ["GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET"] = "test_secret"
        store = create_client_storage()
        self.assertIsInstance(store, FernetEncryptionWrapper)
        self.assertIsInstance(store.key_value, MemoryStore)

    def test_create_client_storage_filetree_with_path(self):
        """Tests creating a filetree store with explicit path."""
        path = os.path.join(self.temp_dir, "filetree_storage")
        os.environ["GOOGLE_ADS_MCP_STORAGE_TYPE"] = "filetree"
        os.environ["GOOGLE_ADS_MCP_STORAGE_PATH"] = path
        os.environ["GOOGLE_ADS_MCP_JWT_SIGNING_KEY"] = "my_jwt_key_123456"
        store = create_client_storage()
        self.assertIsInstance(store, FernetEncryptionWrapper)
        self.assertIsInstance(store.key_value, FileTreeStore)
        self.assertTrue(os.path.exists(path))

    def test_create_client_storage_filetree_env_var(self):
        """Tests creating a filetree store via environment variables."""
        path = os.path.join(self.temp_dir, "filetree_env")
        os.environ["GOOGLE_ADS_MCP_STORAGE_PATH"] = path
        os.environ["GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET"] = "sec"
        store = create_client_storage()
        self.assertIsInstance(store, FernetEncryptionWrapper)
        self.assertIsInstance(store.key_value, FileTreeStore)

    def test_create_client_storage_filetree_supports_url_keys(self):
        """CIMD client IDs can be persisted when they are URL values."""
        path = os.path.join(self.temp_dir, "filetree_url_keys")
        os.environ["GOOGLE_ADS_MCP_STORAGE_TYPE"] = "filetree"
        os.environ["GOOGLE_ADS_MCP_STORAGE_PATH"] = path
        os.environ["GOOGLE_ADS_MCP_STORAGE_DISABLE_ENCRYPTION"] = "true"
        store = create_client_storage()

        async def round_trip_url_key():
            key = "https://chatgpt.com/oauth/codex/test-client"
            collection = "mcp-oauth-proxy-clients"
            value = {"client_id": key}
            await store.put(key, value, collection=collection)
            self.assertEqual(await store.get(key, collection=collection), value)
            self.assertTrue(pathlib.Path(path, collection).is_dir())

        asyncio.run(round_trip_url_key())

    def test_create_client_storage_filetree_missing_path_raises(self):
        """Tests that filetree storage without a path raises ValueError."""
        os.environ["GOOGLE_ADS_MCP_STORAGE_TYPE"] = "filetree"
        with self.assertRaises(ValueError):
            create_client_storage()

    @unittest.skipUnless(HAS_REDIS, "redis package not installed")
    def test_create_client_storage_redis(self):
        """Tests creating a redis store."""
        os.environ["GOOGLE_ADS_MCP_STORAGE_REDIS_URL"] = (
            "redis://localhost:6379/1"
        )
        os.environ["GOOGLE_ADS_MCP_STORAGE_DISABLE_ENCRYPTION"] = "true"
        store = create_client_storage()
        self.assertIsInstance(store, RedisStore)

    @unittest.skipUnless(HAS_FIRESTORE, "firestore package not installed")
    @patch("key_value.aio.stores.firestore.FirestoreStore")
    def test_create_client_storage_firestore(self, mock_store):
        """Tests creating a firestore store.

        The store is patched because building a real one resolves Application
        Default Credentials, which are not available in every test
        environment. The sanitization strategies are asserted because dropping
        them would leave CIMD client ids, which are URLs, as invalid Firestore
        document ids.
        """
        os.environ["GOOGLE_ADS_MCP_STORAGE_TYPE"] = "firestore"
        os.environ["GOOGLE_ADS_MCP_STORAGE_FIRESTORE_PROJECT"] = "test-project"
        os.environ["GOOGLE_ADS_MCP_STORAGE_FIRESTORE_DATABASE"] = "test-db"
        os.environ["GOOGLE_ADS_MCP_STORAGE_DISABLE_ENCRYPTION"] = "true"
        store = create_client_storage()
        _, kwargs = mock_store.call_args
        self.assertEqual(kwargs["project"], "test-project")
        self.assertEqual(kwargs["database"], "test-db")
        self.assertIn("key_sanitization_strategy", kwargs)
        self.assertIn("collection_sanitization_strategy", kwargs)
        self.assertIs(store, mock_store.return_value)

    @unittest.skipUnless(HAS_FIRESTORE, "firestore package not installed")
    @patch("key_value.aio.stores.firestore.FirestoreStore")
    def test_create_client_storage_firestore_document_ids(self, mock_store):
        """Keys with a reserved prefix are hashed, other ids stay the same."""
        os.environ["GOOGLE_ADS_MCP_STORAGE_TYPE"] = "firestore"
        create_client_storage()
        strategy = mock_store.call_args.kwargs["key_sanitization_strategy"]

        def document_id(key):
            strategy.validate(key)
            return strategy.sanitize(key)

        reserved = ["H_dPV-RfD5PBlfCC", "S_dPV-RfD5PBlfCC"]
        # A key that looks like the id of another key must not share it.
        reserved.append(document_id(reserved[0]))
        ids = [document_id(key) for key in reserved]
        for id_ in ids:
            self.assertRegex(id_, r"^H_[0-9a-f]{64}$")
        self.assertEqual(len(set(ids)), len(reserved))

        stock = FirestoreV1KeySanitizationStrategy()
        for key in (
            "dPV-RfD5PBlfCC",
            "https://chatgpt.com/oauth/codex/test-client",
            "a" * 2000,
        ):
            self.assertEqual(document_id(key), stock.sanitize(key))

    @unittest.skipUnless(HAS_FIRESTORE, "firestore package not installed")
    @patch("key_value.aio.stores.firestore.FirestoreStore")
    def test_create_client_storage_firestore_env_var(self, mock_store):
        """Tests that the firestore project alone selects firestore."""
        os.environ["GOOGLE_ADS_MCP_STORAGE_FIRESTORE_PROJECT"] = "test-project"
        os.environ["GOOGLE_ADS_MCP_STORAGE_DISABLE_ENCRYPTION"] = "true"
        store = create_client_storage()
        _, kwargs = mock_store.call_args
        self.assertEqual(kwargs["project"], "test-project")
        self.assertIsNone(kwargs["database"])
        self.assertIs(store, mock_store.return_value)

    def test_create_client_storage_disable_encryption(self):
        """Tests disabling encryption wrapper."""
        os.environ["GOOGLE_ADS_MCP_STORAGE_TYPE"] = "memory"
        os.environ["GOOGLE_ADS_MCP_STORAGE_DISABLE_ENCRYPTION"] = "true"
        store = create_client_storage()
        self.assertIsInstance(store, MemoryStore)

    def test_create_client_storage_unsupported_type_raises(self):
        """Tests that unsupported storage type raises ValueError."""
        os.environ["GOOGLE_ADS_MCP_STORAGE_TYPE"] = "invalid_type"
        with self.assertRaises(ValueError):
            create_client_storage()

    def _reload_coordinator(self):
        """Reloads ads_mcp.coordinator and schedules a clean reload on cleanup."""

        def _cleanup_reload():
            for key in self.env_keys:
                os.environ.pop(key, None)
            try:
                importlib.reload(coord)
            finally:
                for key, val in self.orig_env.items():
                    os.environ[key] = val

        self.addCleanup(_cleanup_reload)
        importlib.reload(coord)

    @patch("fastmcp.server.auth.providers.google.GoogleProvider")
    def test_coordinator_init_with_jwt_signing_key_and_storage(
        self, mock_provider
    ):
        """Tests initializing coordinator when auth env vars are provided."""
        os.environ["GOOGLE_ADS_MCP_OAUTH_CLIENT_ID"] = "dummy_client_id"
        os.environ["GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET"] = "dummy_client_secret"
        os.environ["GOOGLE_ADS_MCP_JWT_SIGNING_KEY"] = "custom_jwt_signing_key"
        os.environ["GOOGLE_ADS_MCP_STORAGE_TYPE"] = "memory"

        mock_provider.reset_mock()
        self._reload_coordinator()

        mock_provider.assert_called_once()
        _, kwargs = mock_provider.call_args
        self.assertEqual(kwargs["client_id"], "dummy_client_id")
        self.assertEqual(kwargs["client_secret"], "dummy_client_secret")
        self.assertEqual(kwargs["jwt_signing_key"], "custom_jwt_signing_key")
        self.assertIn("client_storage", kwargs)
        self.assertIsInstance(kwargs["client_storage"], FernetEncryptionWrapper)
        self.assertEqual(
            kwargs["allowed_client_redirect_uris"],
            list(coord.DEFAULT_ALLOWED_REDIRECT_URIS),
        )

    @patch("fastmcp.server.auth.providers.google.GoogleProvider")
    def test_coordinator_init_with_custom_allowed_redirect_uris(
        self, mock_provider
    ):
        """Coordinator passes parsed GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS to GoogleProvider."""
        os.environ["GOOGLE_ADS_MCP_OAUTH_CLIENT_ID"] = "dummy_client_id"
        os.environ["GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET"] = "dummy_client_secret"
        os.environ["GOOGLE_ADS_MCP_STORAGE_TYPE"] = "memory"
        os.environ["GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS"] = (
            "https://claude.ai/api/mcp/auth_callback, "
            "https://claude.com/api/mcp/auth_callback, "
            "http://localhost:*"
        )

        mock_provider.reset_mock()
        self._reload_coordinator()

        mock_provider.assert_called_once()
        _, kwargs = mock_provider.call_args
        self.assertEqual(
            kwargs["allowed_client_redirect_uris"],
            [
                "https://claude.ai/api/mcp/auth_callback",
                "https://claude.com/api/mcp/auth_callback",
                "http://localhost:*",
            ],
        )

    @patch("fastmcp.server.auth.providers.google.GoogleProvider")
    def test_coordinator_init_with_wildcard_allowed_redirect_uris(
        self, mock_provider
    ):
        """Coordinator passes None and logs a warning when set to '*'."""
        os.environ["GOOGLE_ADS_MCP_OAUTH_CLIENT_ID"] = "dummy_client_id"
        os.environ["GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET"] = "dummy_client_secret"
        os.environ["GOOGLE_ADS_MCP_STORAGE_TYPE"] = "memory"
        os.environ["GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS"] = "*"

        mock_provider.reset_mock()
        with self.assertLogs(
            "ads_mcp.coordinator", level=logging.WARNING
        ) as cm:
            self._reload_coordinator()

        mock_provider.assert_called_once()
        _, kwargs = mock_provider.call_args
        self.assertIsNone(kwargs["allowed_client_redirect_uris"])
        self.assertTrue(
            any("GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS" in m for m in cm.output)
        )

    def test_coordinator_init_invalid_redirect_uris_raises_in_oauth_mode(self):
        """Malformed redirect URI allowlist fails startup in OAuth mode."""
        os.environ["GOOGLE_ADS_MCP_OAUTH_CLIENT_ID"] = "dummy_client_id"
        os.environ["GOOGLE_ADS_MCP_OAUTH_CLIENT_SECRET"] = "dummy_client_secret"
        os.environ["GOOGLE_ADS_MCP_STORAGE_TYPE"] = "memory"
        os.environ["GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS"] = "not-a-valid-uri"

        with self.assertRaises(ValueError):
            self._reload_coordinator()

    def test_coordinator_init_ignores_redirect_uris_without_oauth(self):
        """In stdio/ADC mode, redirect URI allowlist is unused."""
        os.environ["GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS"] = "not-a-valid-uri"
        self._reload_coordinator()
        self.assertIsNone(coord.mcp.auth)

    def test_get_allowed_client_redirect_uris_defaults_to_loopback(self):
        """Unset or blank env var defaults to loopback-only patterns."""
        for value in (None, "", "   "):
            with self.subTest(value=value):
                if value is None:
                    os.environ.pop("GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS", None)
                else:
                    os.environ["GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS"] = value

                with self.assertLogs(
                    "ads_mcp.coordinator", level=logging.INFO
                ) as cm:
                    patterns = coord.get_allowed_client_redirect_uris()

                self.assertEqual(
                    patterns,
                    [
                        "http://localhost:*",
                        "http://127.0.0.1:*",
                        "http://[::1]:*",
                    ],
                )
                self.assertTrue(
                    any("loopback" in msg for msg in cm.output),
                )

    def test_get_allowed_client_redirect_uris_parses_and_deduplicates(self):
        """Comma-separated patterns are trimmed, validated, and deduplicated."""
        os.environ["GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS"] = (
            " https://claude.ai/api/mcp/auth_callback ,\n"
            "https://*.example.com/*, "
            "https://app.example.com:8443/auth/*, "
            "http://localhost:*, "
            "http://[::1]:8080/cb, "
            "cursor://anysphere.cursor-retrieval/oauth/callback, "
            "com.example.app:/oauth/callback, "
            "http://localhost:*,"
        )
        patterns = coord.get_allowed_client_redirect_uris()
        self.assertEqual(
            patterns,
            [
                "https://claude.ai/api/mcp/auth_callback",
                "https://*.example.com/*",
                "https://app.example.com:8443/auth/*",
                "http://localhost:*",
                "http://[::1]:8080/cb",
                "cursor://anysphere.cursor-retrieval/oauth/callback",
                "com.example.app:/oauth/callback",
            ],
        )

    def test_get_allowed_client_redirect_uris_wildcard_opt_out(self):
        """Explicit '*' returns None and logs a security warning."""
        os.environ["GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS"] = " * "
        with self.assertLogs(
            "ads_mcp.coordinator", level=logging.WARNING
        ) as cm:
            self.assertIsNone(coord.get_allowed_client_redirect_uris())
        self.assertTrue(
            any("not recommended for production" in m for m in cm.output)
        )

    def test_get_allowed_client_redirect_uris_rejects_invalid_values(self):
        """Malformed, unsafe, or ambiguous patterns raise ValueError."""
        invalid_values = [
            ",",
            " , , ",
            "https://claude.ai/api/mcp/auth_callback, *",
            "claude.ai/api/mcp/auth_callback",
            "localhost:8080",
            "localhost:*",
            "http://localhost:* http://127.0.0.1:*",
            "https://claude.ai/\x1fcallback",
            "https://claude.ai/\tcallback",
            "javascript:alert(1)",
            "data:text/html,hi",
            "file:///etc/passwd",
            "vbscript:msgbox(1)",
            "https://",
            "https:///callback",
            "http:/callback",
            "https://claude.ai/api/mcp/auth_callback#fragment",
            "http://localhost@evil.example/callback",
            "https://claude.ai\\@evil.example/callback",
            "https://claude.ai/api/../steal",
            "https://claude.ai/api/%2e%2e/steal",
            "https://*/*",
            "http://*:*",
            "https://*./*",
            "https://app-*.example.com/callback",
            "https://*.example.*/callback",
            "http://localhost:",
            "http://localhost:abc",
            "http://localhost:0",
            "http://localhost:70000",
            "http://::1:8080/callback",
            "http://[::1",
            "http://[::1]extra/callback",
            "http://[]:8080/callback",
        ]
        for raw_value in invalid_values:
            with self.subTest(raw_value=raw_value):
                os.environ["GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS"] = raw_value
                with self.assertRaises(ValueError):
                    coord.get_allowed_client_redirect_uris()

    def test_google_provider_default_blocks_non_loopback_redirect_uris(self):
        """End-to-end check that default allowlist blocks GHSA-pc6w-vp76-m8qc."""
        allowed = coord.get_allowed_client_redirect_uris()
        provider = GoogleProvider(
            client_id="upstream-client-id",
            client_secret="upstream-client-secret",
            base_url="https://ads-mcp.example.run.app",
            client_storage=MemoryStore(),
            allowed_client_redirect_uris=allowed,
        )

        async def _verify():
            # Loopback registrations succeed.
            await provider.register_client(
                OAuthClientInformationFull(
                    client_id="local-client",
                    redirect_uris=[
                        AnyUrl("http://localhost:5173/callback"),
                        AnyUrl("http://127.0.0.1:43210/callback"),
                        AnyUrl("http://[::1]:43210/callback"),
                    ],
                )
            )

            # Attacker redirect URIs and bypass spellings are rejected at DCR.
            for bad_uri in (
                "https://attacker.example/steal",
                "https://claude.ai/api/mcp/auth_callback",
                "http://localhost@attacker.example/callback",
                "http://localhost.attacker.example/callback",
            ):
                with self.assertRaises(RegistrationError):
                    await provider.register_client(
                        OAuthClientInformationFull(
                            client_id="bad-client",
                            redirect_uris=[AnyUrl(bad_uri)],
                        )
                    )

            # Synthesized upstream client_id also enforces the allowlist.
            synthesized = await provider.get_client("upstream-client-id")
            self.assertIsNotNone(synthesized)
            assert synthesized is not None
            self.assertEqual(
                str(
                    synthesized.validate_redirect_uri(
                        AnyUrl("http://127.0.0.1:9999/cb")
                    )
                ),
                "http://127.0.0.1:9999/cb",
            )
            with self.assertRaises(InvalidRedirectUriError):
                synthesized.validate_redirect_uri(
                    AnyUrl("https://attacker.example/steal")
                )

            # CIMD manager also receives the allowlist.
            self.assertIsNotNone(provider._cimd_manager)
            assert provider._cimd_manager is not None
            self.assertEqual(
                provider._cimd_manager.allowed_redirect_uri_patterns,
                allowed,
            )

        asyncio.run(_verify())

    def test_google_provider_enforces_configured_allowlist_and_stored_clients(
        self,
    ):
        """Configured allowlist permits listed clients and retroactively blocks older stored clients."""
        shared_storage = MemoryStore()

        # Simulate a client previously registered before the allowlist was added.
        legacy_provider = GoogleProvider(
            client_id="upstream-client-id",
            client_secret="upstream-client-secret",
            base_url="https://ads-mcp.example.run.app",
            client_storage=shared_storage,
            allowed_client_redirect_uris=None,
        )

        os.environ["GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS"] = (
            "https://claude.ai/api/mcp/auth_callback,http://localhost:*"
        )
        hardened_provider = GoogleProvider(
            client_id="upstream-client-id",
            client_secret="upstream-client-secret",
            base_url="https://ads-mcp.example.run.app",
            client_storage=shared_storage,
            allowed_client_redirect_uris=(
                coord.get_allowed_client_redirect_uris()
            ),
        )

        async def _verify():
            await legacy_provider.register_client(
                OAuthClientInformationFull(
                    client_id="preexisting-attacker",
                    redirect_uris=[AnyUrl("https://attacker.example/steal")],
                )
            )

            # Allowlisted remote client succeeds.
            await hardened_provider.register_client(
                OAuthClientInformationFull(
                    client_id="claude-web",
                    redirect_uris=[
                        AnyUrl("https://claude.ai/api/mcp/auth_callback")
                    ],
                )
            )

            # Unlisted path on same host is rejected.
            with self.assertRaises(RegistrationError):
                await hardened_provider.register_client(
                    OAuthClientInformationFull(
                        client_id="claude-other-path",
                        redirect_uris=[AnyUrl("https://claude.ai/other")],
                    )
                )

            # Pre-existing stored attacker client is rejected on lookup.
            stored_attacker = await hardened_provider.get_client(
                "preexisting-attacker"
            )
            self.assertIsNotNone(stored_attacker)
            assert stored_attacker is not None
            with self.assertRaises(InvalidRedirectUriError):
                stored_attacker.validate_redirect_uri(
                    AnyUrl("https://attacker.example/steal")
                )

        asyncio.run(_verify())

    def test_google_provider_wildcard_allows_external_but_rejects_unsafe(self):
        """Explicit '*' restores unrestricted DCR while keeping unsafe schemes blocked."""
        os.environ["GOOGLE_ADS_MCP_ALLOWED_REDIRECT_URIS"] = "*"
        with self.assertLogs("ads_mcp.coordinator", level=logging.WARNING):
            allowed = coord.get_allowed_client_redirect_uris()

        provider = GoogleProvider(
            client_id="upstream-client-id",
            client_secret="upstream-client-secret",
            base_url="https://ads-mcp.example.run.app",
            client_storage=MemoryStore(),
            allowed_client_redirect_uris=allowed,
        )

        async def _verify():
            await provider.register_client(
                OAuthClientInformationFull(
                    client_id="external-client",
                    redirect_uris=[AnyUrl("https://custom-client.example/cb")],
                )
            )
            with self.assertRaises(RegistrationError):
                await provider.register_client(
                    OAuthClientInformationFull(
                        client_id="xss-client",
                        redirect_uris=[AnyUrl("javascript:alert(1)")],
                    )
                )

        asyncio.run(_verify())


if __name__ == "__main__":
    unittest.main()
