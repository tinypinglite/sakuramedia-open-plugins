from __future__ import annotations

import json
import re
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def test_catalogs_have_same_keys_and_placeholders() -> None:
    zh = json.loads((PLUGIN_ROOT / "i18n" / "zh-CN.json").read_text(encoding="utf-8"))
    en = json.loads((PLUGIN_ROOT / "i18n" / "en.json").read_text(encoding="utf-8"))
    assert set(zh) == set(en)
    for key in zh:
        assert set(_PLACEHOLDER.findall(zh[key])) == set(
            _PLACEHOLDER.findall(en[key])
        )
