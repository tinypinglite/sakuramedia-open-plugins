"""Assemble a pure-Python plugin zip with manifest, source files, and assets."""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import zipfile
from pathlib import Path

MAX_ZIP_BYTES = 100 * 1024 * 1024
MAX_UNPACKED_BYTES = 500 * 1024 * 1024
MAX_FILES = 5000

EXCLUDED_DIRS = {
    "tests",
    "data",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".git",
}
EXCLUDED_FILES = {
    ".gitignore",
    ".DS_Store",
}
EXCLUDED_SUFFIXES = {
    ".pyc",
    ".pyo",
    ".so",
    ".pyd",
}


def fail(message: str) -> None:
    raise SystemExit(f"package failed: {message}")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def should_include(relative: Path) -> bool:
    for part in relative.parts[:-1]:
        if part in EXCLUDED_DIRS or part.startswith("."):
            return False
    name = relative.name
    if name in EXCLUDED_FILES or name.startswith("."):
        return False
    return relative.suffix.lower() not in EXCLUDED_SUFFIXES


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--plugin-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--release-api-url", required=True)
    args = parser.parse_args()

    plugin_dir = Path(args.plugin_dir).resolve()
    manifest_path = plugin_dir / "manifest.json"
    if not manifest_path.is_file():
        fail(f"missing {manifest_path}")
    if not (plugin_dir / "__init__.py").is_file():
        fail(f"missing {plugin_dir / '__init__.py'}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    plugin_id = manifest["plugin_id"]
    version = manifest["version"]
    manifest["release_api_url"] = args.release_api_url

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    package_dir = output_dir / plugin_id
    shutil.rmtree(package_dir, ignore_errors=True)
    package_dir.mkdir(parents=True)

    for source in sorted(plugin_dir.rglob("*")):
        if not source.is_file():
            continue
        relative = source.relative_to(plugin_dir)
        if not should_include(relative):
            continue
        target = package_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)

    (package_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    py_files = [path for path in package_dir.rglob("*.py") if path.is_file()]
    if not py_files:
        fail("package contains no .py files")

    files = sorted(path for path in package_dir.rglob("*") if path.is_file())
    if len(files) > MAX_FILES:
        fail(f"too many files: {len(files)}")
    unpacked = sum(path.stat().st_size for path in files)
    if unpacked > MAX_UNPACKED_BYTES:
        fail(f"unpacked size too large: {unpacked}")

    zip_path = output_dir / f"{plugin_id}-{version}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(package_dir).as_posix())
    zip_size = zip_path.stat().st_size
    if zip_size > MAX_ZIP_BYTES:
        fail(f"zip size too large: {zip_size}")

    digest = sha256_file(zip_path)
    (output_dir / f"{zip_path.name}.sha256").write_text(
        f"{digest}  {zip_path.name}\n", encoding="utf-8"
    )
    print(f"zip={zip_path}")
    print(f"sha256={digest}")
    print(f"size={zip_size}")
    print(f"files={len(files)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
