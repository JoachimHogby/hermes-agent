"""Regression tests for xAI provider label disambiguation."""

from unittest.mock import patch

from agent.models_dev import ProviderInfo
from hermes_cli.models import provider_label
from hermes_cli.providers import get_label


def test_xai_oauth_provider_label_is_not_collapsed_to_api_key_label():
    """The model picker must distinguish xAI API-key and OAuth providers."""
    provider = ProviderInfo(id="xai", name="xAI", env=("XAI_API_KEY",), api="")
    with patch("agent.models_dev.get_provider_info", return_value=provider):
        assert get_label("xai") == "xAI"
    assert get_label("xai-oauth") == "xAI Grok OAuth (SuperGrok / Premium+)"
    assert get_label("grok-oauth") == "xAI Grok OAuth (SuperGrok / Premium+)"


def test_xai_oauth_provider_labels_match_canonical_model_labels():
    """Provider helpers should agree on the OAuth display label."""
    assert get_label("xai-oauth") == provider_label("xai-oauth")
