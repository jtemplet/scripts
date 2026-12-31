#!/usr/bin/env python3
"""Report the release and install state of every Claude/Codex plugin in a directory.

A project counts as a plugin when it sits directly inside the directory and has
.claude-plugin/plugin.json or .codex-plugin/plugin.json. Installed versions come from
the files Claude Code and Codex keep on disk, because `codex plugin list` contacts
remote marketplaces and can hang for minutes.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

MANIFESTS = (".claude-plugin/plugin.json", ".codex-plugin/plugin.json")
GIT_TIMEOUT_SECONDS = 30
NOT_INSTALLED = "-"

BOLD, GREEN, YELLOW, RESET = "\033[1m", "\033[32m", "\033[33m", "\033[0m"

VERSION = re.compile(
    r"v?(\d+)\.(\d+)\.(\d+)(?:-(?P<prerelease>[0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?"
)

type GitRunner = Callable[..., str]
type InstalledVersions = dict[str, set[str]]
type PrereleasePart = tuple[bool, int, str]
type VersionKey = tuple[tuple[int, ...], bool, tuple[PrereleasePart, ...]]


class PluginStatusError(Exception):
    """A plugin or an install record could not be read."""


@dataclass(frozen=True)
class Release:
    name: str
    latest_tag: str | None
    unpublished_commits: int


@dataclass(frozen=True)
class Host:
    """Claude Code or Codex, with the plugin versions it has installed."""

    label: str
    versions: InstalledVersions

    def versions_of(self, plugin: str) -> list[str]:
        return sorted(self.versions.get(plugin, ()), key=version_sort_key)

    def is_behind(self, release: Release) -> bool:
        latest = version_key(release.latest_tag or "")
        if latest is None:
            return False
        keys = map(version_key, self.versions_of(release.name))
        return any(key is not None and key < latest for key in keys)

    def has_unorderable_version(self, release: Release) -> bool:
        """Say whether an installed version, such as a commit hash, cannot be compared to a tag."""
        if release.latest_tag is None:
            return False
        return any(version_key(version) is None for version in self.versions_of(release.name))


def main() -> int:
    args = parse_args()
    if not args.dev_dir.is_dir():
        print(f"Not a directory: {args.dev_dir}", file=sys.stderr)
        return 1

    try:
        hosts = [claude_host(Path.home() / ".claude-personal"), codex_host(codex_home())]
    except PluginStatusError as error:
        print(error, file=sys.stderr)
        return 1

    repositories = plugin_repositories(args.dev_dir)
    if not repositories:
        print(f"No Claude or Codex plugins found in {args.dev_dir}")
        return 0

    errors = fetch_repositories(repositories) if args.fetch else []
    releases, read_errors = read_releases(repositories)
    errors += read_errors
    print_report(releases, hosts, use_color=sys.stdout.isatty() and "NO_COLOR" not in os.environ)
    for error in errors:
        print(f"⚠️  {error}", file=sys.stderr)
    return 1 if errors else 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="plugin-status",
        description="Show the latest tag, unpublished commits, and installed versions "
        "of each Claude/Codex plugin repository.",
    )
    parser.add_argument(
        "dev_dir",
        nargs="?",
        type=Path,
        default=Path.home() / "Dev",
        help="directory that holds the projects (default: ~/Dev)",
    )
    parser.add_argument(
        "-f",
        "--fetch",
        action="store_true",
        help="fetch commits and tags from origin first (default: use the local clones as they are)",
    )
    return parser.parse_args()


def plugin_repositories(dev_dir: Path) -> list[Path]:
    return sorted(
        project
        for project in dev_dir.iterdir()
        if any((project / manifest).is_file() for manifest in MANIFESTS)
    )


def fetch_repositories(repositories: list[Path]) -> list[str]:
    """Fetch each repository that has an origin, and return a message for each failure."""

    def fetch(repository: Path) -> str | None:
        try:
            if "origin" in run_git(repository, "remote").split():
                run_git(repository, "fetch", "origin", "--tags")
        except PluginStatusError as error:
            return f"{error} (showing local data)"
        return None

    with ThreadPoolExecutor() as pool:
        return [message for message in pool.map(fetch, repositories) if message]


def read_releases(repositories: list[Path]) -> tuple[list[Release], list[str]]:
    def read(repository: Path) -> Release | PluginStatusError:
        try:
            return read_release(repository, run_git)
        except PluginStatusError as error:
            return error

    with ThreadPoolExecutor() as pool:
        results = list(pool.map(read, repositories))
    releases = [result for result in results if isinstance(result, Release)]
    errors = [str(result) for result in results if isinstance(result, PluginStatusError)]
    return sorted(releases, key=lambda release: release.name), errors


def read_release(repository: Path, git: GitRunner) -> Release:
    name = plugin_name(repository)
    # Ordered here, not by `git tag --sort`, which puts v1.0.0-rc.1 above v1.0.0.
    tags = [
        tag
        for tag in git(repository, "tag", "--list", "v*").splitlines()
        if version_key(tag) is not None
    ]
    latest_tag = max(tags, key=version_sort_key, default=None)
    excluded = [f"^refs/tags/{latest_tag}"] if latest_tag else []
    count = git(repository, "rev-list", "--count", *release_refs(repository, git), *excluded)
    return Release(name, latest_tag, int(count))


def plugin_name(repository: Path) -> str:
    manifest = next(path for name in MANIFESTS if (path := repository / name).is_file())
    name = read_json(manifest).get("name")
    if not isinstance(name, str) or not name:
        raise PluginStatusError(f"{manifest} has no plugin name")
    return name


def release_refs(repository: Path, git: GitRunner) -> list[str]:
    """Return the refs a release is cut from: the default branch here and on origin.

    HEAD can be a feature branch, whose commits a release would not include.
    """
    remote_ref = "refs/remotes/origin/HEAD"
    refs = git(repository, "for-each-ref", "--format=%(symref)", remote_ref).split()
    if not refs:
        return ["HEAD"]
    local_ref = refs[0].replace("refs/remotes/origin/", "refs/heads/", 1)
    return git(repository, "for-each-ref", "--format=%(refname)", refs[0], local_ref).split()


def run_git(repository: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repository), *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=True,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except subprocess.CalledProcessError as error:
        reason = error.stderr.strip()
        raise PluginStatusError(f"{repository.name}: git {args[0]} failed: {reason}") from error
    except subprocess.TimeoutExpired as error:
        reason = f"no answer in {GIT_TIMEOUT_SECONDS} seconds"
        raise PluginStatusError(f"{repository.name}: git {args[0]} failed: {reason}") from error
    return result.stdout.strip()


def claude_host(config_dir: Path) -> Host:
    record = config_dir / "plugins" / "installed_plugins.json"
    versions: InstalledVersions = {}
    for plugin_id, installs in claude_installs(record).items():
        name = plugin_id.partition("@")[0]
        versions.setdefault(name, set()).update(claude_install_versions(plugin_id, installs))
    return Host("CLAUDE (personal)", versions)


def claude_installs(record: Path) -> dict:
    if not record.is_file():
        return {}
    installs = read_json(record).get("plugins", {})
    if not isinstance(installs, dict):
        raise PluginStatusError(f'Could not read {record}: "plugins" is not a JSON object')
    return installs


def claude_install_versions(plugin_id: str, installs: object) -> set[str]:
    if not isinstance(installs, list):
        raise PluginStatusError(f"The install record of {plugin_id} is not a list of installs")
    return {claude_install_version(plugin_id, install) for install in installs}


def claude_install_version(plugin_id: str, install: object) -> str:
    version = install.get("version") if isinstance(install, dict) else None
    if not isinstance(version, str) or not version:
        raise PluginStatusError(f"An install of {plugin_id} has no version in its install record")
    return version


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def codex_host(home: Path) -> Host:
    """Read the plugins in config.toml, then the version directory each has in the cache."""
    config = home / "config.toml"
    versions: InstalledVersions = {}
    for plugin_id in read_toml(config).get("plugins", {}) if config.is_file() else ():
        name, _, marketplace = plugin_id.partition("@")
        cache = home / "plugins" / "cache" / marketplace / name
        cached = [path.name for path in cache.glob("[!.]*") if path.is_dir()]
        if cached:
            versions.setdefault(name, set()).add(max(cached, key=version_sort_key))
    return Host("CODEX", versions)


def read_json(path: Path) -> dict:
    try:
        content = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise PluginStatusError(f"Could not read {path}: {error}") from error
    if not isinstance(content, dict):
        raise PluginStatusError(f"Could not read {path}: it does not hold a JSON object")
    return content


def read_toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise PluginStatusError(f"Could not read {path}: {error}") from error


def version_sort_key(version: str) -> tuple[bool, VersionKey | tuple[()]]:
    """Order any version text. Text that version_key cannot order, such as a hash, sorts lowest."""
    key = version_key(version)
    return (key is not None, key or ())


def version_key(version: str) -> VersionKey | None:
    """Order MAJOR.MINOR.PATCH versions as Semantic Versioning does, or return None for other text.

    A pre-release such as 1.0.0-rc.1 orders below 1.0.0. Build metadata after "+" is ignored.
    """
    match = VERSION.fullmatch(version)
    if not match:
        return None
    core = tuple(int(part) for part in match.group(1, 2, 3))
    prerelease = match["prerelease"]
    if prerelease is None:
        return (core, True, ())
    return (core, False, tuple(map(prerelease_part_key, prerelease.split("."))))


def prerelease_part_key(part: str) -> PrereleasePart:
    """Order one dot-separated pre-release part: a number sorts below text, as in rc.2 < rc.beta."""
    return (False, int(part), "") if part.isdigit() else (True, 0, part)


def print_report(releases: list[Release], hosts: list[Host], *, use_color: bool) -> None:
    header = ["PLUGIN", "LATEST TAG", "COMMITS SINCE", *(host.label for host in hosts), "TO DO"]
    rows = [report_cells(release, hosts) for release in releases]
    widths = [max(map(len, column)) for column in zip(header, *rows, strict=True)]

    def line(cells: list[str]) -> str:
        padded = (cell.ljust(width) for cell, width in zip(cells, widths, strict=True))
        return "  ".join(padded).rstrip()

    def paint(text: str, color: str) -> str:
        return f"{color}{text}{RESET}" if use_color else text

    print(paint(line(header), BOLD))
    for cells in rows:
        print(paint(line(cells), GREEN if cells[-1] == "nothing" else YELLOW))


def report_cells(release: Release, hosts: list[Host]) -> list[str]:
    installed = [", ".join(host.versions_of(release.name)) or NOT_INSTALLED for host in hosts]
    to_do = ["publish"] if release.unpublished_commits else []
    to_do += [f"update {host.label}" for host in hosts if host.is_behind(release)]
    to_do += [f"check {host.label}" for host in hosts if host.has_unorderable_version(release)]
    return [
        release.name,
        release.latest_tag or "none",
        str(release.unpublished_commits),
        *installed,
        ", ".join(to_do) or "nothing",
    ]


if __name__ == "__main__":
    sys.exit(main())
