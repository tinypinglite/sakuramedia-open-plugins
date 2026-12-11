from __future__ import annotations

import pytest
from pydantic import ValidationError

from sakuramedia_r18dev_metadata.settings import (
    DEFAULT_DATASET_MANIFEST_URL,
    Settings,
)


def test_settings_defaults() -> None:
    cfg = Settings()
    assert cfg.metadata_language == "auto"
    assert cfg.dataset_manifest_url == DEFAULT_DATASET_MANIFEST_URL
    assert cfg.mirror_url_prefix == ""
    assert cfg.timeout_seconds == 20
    assert cfg.download_timeout_seconds == 300


def test_settings_normalizes_mirror_prefix() -> None:
    cfg = Settings(mirror_url_prefix="https://gh-proxy.com")
    assert cfg.mirror_url_prefix == "https://gh-proxy.com/"


def test_settings_rejects_invalid_manifest_url() -> None:
    with pytest.raises(ValidationError):
        Settings(dataset_manifest_url="ftp://example.com/manifest.json")
    with pytest.raises(ValidationError):
        Settings(dataset_manifest_url="not-a-url")
    with pytest.raises(ValidationError):
        Settings(mirror_url_prefix="not-a-url")


def test_settings_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        Settings.model_validate({"unknown_key": 1})
