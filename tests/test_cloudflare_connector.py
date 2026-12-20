"""Cloudflare connector unit tests — registration and Discovery-flavour metadata."""

from __future__ import annotations

from base64 import b64encode

import pytest

from broker.connectors.registry import ConnectorRegistry
from broker.models.connector_config import AppConnectorCredentials


@pytest.fixture(autouse=True)
def clear_registry():
    ConnectorRegistry.clear()
    yield
    ConnectorRegistry.clear()


@pytest.fixture
def cloudflare_connector():
    from connectors.cloudflare.adapter import CloudflareConnector

    connector = ConnectorRegistry.get("cloudflare")
    if connector is None:
        ConnectorRegistry.auto_register(CloudflareConnector)
        connector = ConnectorRegistry.get("cloudflare")
    assert connector is not None
    return connector


class TestRegistration:
    def test_auto_registers_with_name_cloudflare(self, cloudflare_connector):
        assert cloudflare_connector.meta.name == "cloudflare"

    def test_display_name(self, cloudflare_connector):
        assert cloudflare_connector.meta.display_name == "Cloudflare"

    def test_is_discovery_flavour(self, cloudflare_connector):
        assert cloudflare_connector.meta.uses_discovery is True
        # Cloudflare publishes its metadata for the /mcp endpoint only, not for the bare host.
        assert cloudflare_connector.meta.mcp_oauth_url == "https://mcp.cloudflare.com/mcp"


class TestTokenAuth:
    def test_credentials_go_in_the_header_as_registered(self, cloudflare_connector):
        """Discovery registers as client_secret_basic; Cloudflare refuses any other method."""
        credentials = AppConnectorCredentials(client_id="my_id", client_secret="my_secret")
        headers, body = cloudflare_connector.build_token_request_auth(credentials)
        assert headers == {"Authorization": f"Basic {b64encode(b'my_id:my_secret').decode()}"}
        assert body == {}
