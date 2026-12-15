from __future__ import annotations

from types import MappingProxyType

import pytest
from pydantic import ValidationError
from sakuramedia_115_provider.settings import Cloud115ProviderSettings


def test_defaults_and_ignores_deprecated_hls_workers() -> None:
    settings = Cloud115ProviderSettings()
    assert settings.auto_delete_after_import is False

    upgraded = Cloud115ProviderSettings(thumbnail_hls_max_workers=8, auto_delete_after_import=True)
    assert upgraded.auto_delete_after_import is True
    assert "thumbnail_hls_max_workers" not in Cloud115ProviderSettings.model_fields

    # 宿主传入的 context.settings 经 _freeze_settings 冻结为 MappingProxyType
    frozen = MappingProxyType({"thumbnail_hls_max_workers": 6, "auto_delete_after_import": True})
    upgraded_from_frozen = Cloud115ProviderSettings.model_validate(frozen)
    assert upgraded_from_frozen.auto_delete_after_import is True


def test_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        Cloud115ProviderSettings(unknown_field=1)
