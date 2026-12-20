"""Validate the exact distributions that CI will upload."""

import os
import re
import subprocess
import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

from packaging.utils import parse_sdist_filename
from packaging.utils import parse_wheel_filename
from packaging.version import Version


def check_release(version: Version) -> None:
    tag = os.environ["RELEASE_TAG"]
    if not re.fullmatch(r"v\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?", tag):
        raise SystemExit(f"Invalid release tag {tag!r}")
    if tag != f"v{version}":
        raise SystemExit(f"Tag {tag} does not match package version {version}")
    if os.environ["PRERELEASE"] != str(version.is_prerelease).lower():
        raise SystemExit("GitHub pre-release selection disagrees with the tag")
    subprocess.run(
        ["git", "merge-base", "--is-ancestor", "HEAD", "refs/remotes/origin/main"],
        check=True,
    )


def check_files(names: list[str]) -> None:
    for name in names:
        path = Path(name)
        if path.name == "pyproject.toml":
            continue
        if path.name.startswith(".env") or path.suffix.lower() in {
            ".toml",
            ".yml",
            ".yaml",
            ".json",
            ".pem",
            ".key",
            ".p12",
        }:
            raise SystemExit(f"Unexpected configuration or credential file: {name}")


def main() -> None:
    (wheel,) = Path("dist").glob("*.whl")
    (source,) = Path("dist").glob("*.tar.gz")
    name, version, _, _ = parse_wheel_filename(wheel.name)
    if name != "onleiharr" or parse_sdist_filename(source.name) != (name, version):
        raise SystemExit("Expected matching Onleiharr wheel and source distribution")

    with zipfile.ZipFile(wheel) as archive:
        check_files(archive.namelist())
        metadata = archive.read(f"onleiharr-{version}.dist-info/METADATA")
    with tarfile.open(source) as sdist:
        check_files(sdist.getnames())
        info = sdist.extractfile(f"onleiharr-{version}/PKG-INFO").read()
    for data in (metadata, info):
        headers = BytesParser().parsebytes(data, headersonly=True)
        if headers["Name"] != name or headers["Version"] != str(version):
            raise SystemExit("Distribution metadata does not match the filename")

    if os.environ["GITHUB_EVENT_NAME"] == "release":
        check_release(version)
    elif os.environ["GITHUB_EVENT_NAME"] == "pull_request":
        if str(version) != os.environ["SETUPTOOLS_SCM_PRETEND_VERSION"]:
            raise SystemExit("Missing pull request version in distribution")

    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as env:
        print(f"PACKAGE_VERSION={version}", file=env)
        print(f"WHEEL_FILE={wheel.name}", file=env)
        print(f"SOURCE_FILE={source.name}", file=env)


if __name__ == "__main__":
    main()
