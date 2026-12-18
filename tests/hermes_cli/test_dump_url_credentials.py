"""Only synthetic configuration, no collection or upload."""
from hermes_cli import debug, dump
from agent.redact import redact_sensitive_text

URL = "https://provider.test/v1?X-Amz-Signature=opaqueval&region=eu"
CLEAN = "https://provider.test/v1?X-Amz-Signature=***&region=eu"


def test_dump_fallback_credentials_are_masked():
    provider = {"base_url": URL, "api_key": "opaque-fallback-value",
                "headers": {"X-Private": "opaque-header-value"}}
    config = {"fallback_providers": [provider]}
    output = dump._config_overrides(config)["fallback_providers"]
    assert CLEAN in output
    assert "opaque-fallback-value" not in output
    assert "opaque-header-value" not in output
    assert provider["api_key"] == "opaque-fallback-value" and provider["base_url"] == URL


def test_dump_is_masked_before_being_attached_to_debug_logs(monkeypatch):
    monkeypatch.setattr(dump, "run_dump", lambda args: print(URL))
    assert debug._capture_dump().strip() == CLEAN


def test_pathless_credentials_keep_authority_and_public_parameters(monkeypatch):
    for sep in ("?", "#"):
        url = f"https://provider.test{sep}token=opaque@remainder&region=eu"
        clean = f"https://provider.test{sep}token=***&region=eu"
        monkeypatch.setattr(dump, "run_dump", lambda args: print(url))
        assert debug._capture_dump().strip() == clean
        assert redact_sensitive_text(url, force=True) == url


def test_strict_masking_preserves_host_with_userinfo():
    url = "https://user:pass@provider.test?token=opaque@remainder"
    assert redact_sensitive_text(url, force=True, redact_url_credentials=True) == (
        "https://user:***@provider.test?token=***"
    )
