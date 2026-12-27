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

"""Test cases for the search tool."""

import unittest
from unittest.mock import MagicMock, patch, mock_open

from google.ads.googleads.v26.services.types.google_ads_service import (
    GoogleAdsRow,
    SearchGoogleAdsStreamResponse,
)
from google.protobuf.field_mask_pb2 import FieldMask

from ads_mcp.tools import search


class TestSearchToolRegistration(unittest.IsolatedAsyncioTestCase):
    """Test cases for the published `search` tool definition."""

    async def test_published_description_includes_hints_and_resources(self):
        """Tests that clients receive the full generated description.

        The description must not stop at the docstring's `Args:` section, or
        the hints and the list of valid resources never reach the model.
        """
        tools = await search.search_mcp.list_tools()
        tool = next(t for t in tools if t.name == "search")
        self.assertIn("### Hints", tool.description)
        self.assertIn("### Valid resources", tool.description)
        self.assertIn("campaign", tool.description)
        self.assertIn("get_resource_metadata", tool.description)

    @patch("ads_mcp.utils.get_googleads_service")
    async def test_unset_values_reach_clients_as_null(self, mock_get_service):
        """Tests that a missing quality score is null and a real 0 stays 0."""
        paths = [
            "ad_group_criterion.quality_info.quality_score",
            "metrics.clicks",
        ]
        batch = SearchGoogleAdsStreamResponse(
            results=[
                GoogleAdsRow(
                    ad_group_criterion={"quality_info": {"quality_score": 7}},
                    metrics={"clicks": 3},
                ),
                GoogleAdsRow(metrics={"clicks": 0}),
            ],
            field_mask=FieldMask(paths=paths),
        )
        mock_get_service.return_value.search_stream.return_value = [batch]

        result = await search.search_mcp.call_tool(
            "search",
            {
                "customer_id": "1234567890",
                "fields": paths,
                "resource": "keyword_view",
            },
        )

        self.assertEqual(
            result.structured_content["result"],
            [
                dict(zip(paths, [7, 3])),
                dict(zip(paths, [None, 0])),
            ],
        )


class TestSearch(unittest.TestCase):
    """Test cases for the search tool."""

    @patch("ads_mcp.utils.get_googleads_service")
    @patch("ads_mcp.utils.format_output_row")
    def test_search_basic(self, mock_format_row, mock_get_service):
        """Tests that the search function constructs the correct query and processes results."""
        # Setup mock service and search stream
        mock_service = MagicMock()
        mock_get_service.return_value = mock_service

        # Mock result results
        mock_batch = MagicMock()
        mock_batch.results = [MagicMock(), MagicMock()]
        mock_batch.field_mask.paths = ["campaign.id", "campaign.name"]
        mock_service.search_stream.return_value = [mock_batch]

        mock_format_row.side_effect = [
            {"id": 1, "name": "C1"},
            {"id": 2, "name": "C2"},
        ]

        # Call search
        results = search.search(
            customer_id="1234567890",
            fields=["campaign.id", "campaign.name"],
            resource="campaign",
            conditions=["campaign.status = 'ENABLED'"],
            orderings=["campaign.name ASC"],
            limit=10,
        )

        # Verify query
        expected_query = (
            "SELECT campaign.id,campaign.name FROM campaign "
            "WHERE campaign.status = 'ENABLED' "
            "ORDER BY campaign.name ASC "
            "LIMIT 10 "
            "PARAMETERS omit_unselected_resource_names=true"
        )
        mock_service.search_stream.assert_called_once_with(
            customer_id="1234567890", query=expected_query
        )

        # Verify results
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["id"], 1)
        self.assertEqual(results[1]["name"], "C2")

    @patch("ads_mcp.utils.get_googleads_service")
    @patch("ads_mcp.utils.format_output_row")
    def test_search_with_int_customer_id(
        self, mock_format_row, mock_get_service
    ):
        """Tests that integer customer_id is sanitized to string of digits."""
        mock_service = MagicMock()
        mock_get_service.return_value = mock_service

        mock_batch = MagicMock()
        mock_batch.results = []
        mock_batch.field_mask.paths = ["campaign.id"]
        mock_service.search_stream.return_value = [mock_batch]

        search.search(
            customer_id=1234567890,
            fields=["campaign.id"],
            resource="campaign",
        )

        mock_service.search_stream.assert_called_once_with(
            customer_id="1234567890",
            query="SELECT campaign.id FROM campaign PARAMETERS omit_unselected_resource_names=true",
        )

    @patch("ads_mcp.utils.get_googleads_service")
    @patch("ads_mcp.utils.format_output_row")
    def test_search_with_hyphenated_customer_id(
        self, mock_format_row, mock_get_service
    ):
        """Tests that hyphenated string customer_id is sanitized to string of digits."""
        mock_service = MagicMock()
        mock_get_service.return_value = mock_service

        mock_batch = MagicMock()
        mock_batch.results = []
        mock_batch.field_mask.paths = ["campaign.id"]
        mock_service.search_stream.return_value = [mock_batch]

        search.search(
            customer_id="123-456-7890",
            fields=["campaign.id"],
            resource="campaign",
        )

        mock_get_service.assert_called_once_with(
            "GoogleAdsService", login_customer_id=None
        )
        mock_service.search_stream.assert_called_once_with(
            customer_id="1234567890",
            query="SELECT campaign.id FROM campaign PARAMETERS omit_unselected_resource_names=true",
        )

    @patch("ads_mcp.utils.get_googleads_service")
    @patch("ads_mcp.utils.format_output_row")
    def test_search_with_login_customer_id(
        self, mock_format_row, mock_get_service
    ):
        """Tests that search forwards login_customer_id to get_googleads_service."""
        mock_service = MagicMock()
        mock_get_service.return_value = mock_service

        mock_batch = MagicMock()
        mock_batch.results = []
        mock_batch.field_mask.paths = ["campaign.id"]
        mock_service.search_stream.return_value = [mock_batch]

        search.search(
            customer_id="123-456-7890",
            fields=["campaign.id"],
            resource="campaign",
            login_customer_id="999-888-7777",
        )

        mock_get_service.assert_called_once_with(
            "GoogleAdsService", login_customer_id="999-888-7777"
        )
        mock_service.search_stream.assert_called_once_with(
            customer_id="1234567890",
            query="SELECT campaign.id FROM campaign PARAMETERS omit_unselected_resource_names=true",
        )

    def test_search_tool_description(self):
        """Tests that the tool description is generated correctly."""
        # Mocking open as if the file exists
        m = mock_open(read_data="resource1: field1, field2")
        with patch("builtins.open", m):
            with patch(
                "ads_mcp.utils.get_gaql_resources_filepath",
                return_value="/fake/path",
            ):
                description = search._search_tool_description()
                self.assertIn("resource1: field1, field2", description)
                self.assertIn("Language Grammar", description)
                self.assertIn("Hints for historical metrics", description)

    def test_search_tool_description_file_not_found(self):
        """Tests that the tool description handles missing file correctly."""
        with patch("builtins.open", side_effect=FileNotFoundError):
            with patch(
                "ads_mcp.utils.get_gaql_resources_filepath",
                return_value="/fake/path",
            ):
                with patch("ads_mcp.utils.logger.error") as mock_log_error:
                    description = search._search_tool_description()
                    self.assertIn(
                        "WARNING: The list of valid resources is missing.",
                        description,
                    )
                    mock_log_error.assert_called_once()

    @patch("ads_mcp.utils.get_googleads_service")
    def test_search_google_ads_exception(self, mock_get_service):
        """Tests that search handles GoogleAdsException and returns an error dict."""
        from google.ads.googleads.errors import GoogleAdsException

        mock_service = MagicMock()
        mock_get_service.return_value = mock_service

        # Mock failure object
        mock_error = MagicMock()
        mock_error.message = "Invalid field name"
        mock_failure = MagicMock()
        mock_failure.errors = [mock_error]

        # Instantiate real exception with dummy args
        mock_ex = GoogleAdsException(
            MagicMock(), MagicMock(), MagicMock(), MagicMock()
        )
        mock_ex.failure = mock_failure
        mock_ex.request_id = "req-123"

        mock_service.search_stream.side_effect = mock_ex

        # Call search and verify it raises ToolError
        from fastmcp.exceptions import ToolError

        with self.assertRaises(ToolError) as context:
            search.search(
                customer_id="1234567890",
                fields=["invalid_field"],
                resource="campaign",
            )

        # Verify error message
        self.assertIn(
            "Google Ads API Error: Invalid field name", str(context.exception)
        )
        self.assertIn("Request ID: req-123", str(context.exception))
