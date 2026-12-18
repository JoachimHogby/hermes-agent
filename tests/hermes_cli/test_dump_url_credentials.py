"""Only synthetic configuration, no collection or upload."""
from hermes_cli import debug, dump

URL = "https://provider.test/v1?X-Amz-Signature=opaqueval&region=eu"
CLEAN = "https://provider.test/v1?X-Amz-Signature=***&region=eu"


def test_dump_fallback_credentials_are_masked():
    config = {"fallback_providers": [{"base_url": URL, "api_key": "sk-test-secret-1234567890"}]}
    output = dump._config_overrides(config)["fallback_providers"]
    assert CLEAN in output
    assert "sk-test-secret-1234567890" not in output


def test_dump_is_masked_before_being_attached_to_debug_logs(monkeypatch):
    monkeypatch.setattr(dump, "run_dump", lambda args: print(URL))
    assert debug._capture_dump().strip() == CLEAN
