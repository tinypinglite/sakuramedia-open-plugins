import json
import zipfile
from pathlib import Path

from sakuramedia_avmoo_metadata.tools.package_plugin import RUNTIME_FILES, build


def test_package_contains_only_runtime_files(tmp_path):
    archive = build(tmp_path)
    source_manifest = json.loads(
        (Path(__file__).parents[1] / "manifest.json").read_text(encoding="utf-8")
    )

    assert archive.name == (
        f"{source_manifest['plugin_id']}-{source_manifest['version']}.zip"
    )
    with zipfile.ZipFile(archive) as package:
        assert set(package.namelist()) == set(RUNTIME_FILES)
        manifest = json.loads(package.read("manifest.json"))
        assert manifest["plugin_id"] == "sakuramedia_avmoo_metadata"
        assert manifest["version"] == source_manifest["version"]
        assert manifest["author"] == "tinypinglite"
