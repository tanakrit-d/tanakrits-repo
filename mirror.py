"""Select and check mirrored releases using the updater's configuration rules."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import quote
from urllib.request import urlopen

from update import (
    app_build_version,
    compile_pattern,
    display_version,
    load_json,
    validate_config,
    version_from_tag,
)


def select_release(
    release: dict[str, Any], app: dict[str, Any], *, build_version: str = ""
) -> dict[str, str]:
    if not app.get("updates_enabled", True):
        raise ValueError("Updates are disconnected for this archived app")
    if release.get("draft") or (
        release.get("prerelease") and not app.get("include_prereleases", False)
    ):
        raise ValueError("Upstream release must be stable and published")
    tag = release["tag_name"]
    if "upstream_tag_regex" in app and not compile_pattern(
        app["upstream_tag_regex"]
    ).fullmatch(tag):
        raise ValueError(f"Unsupported upstream stream tag: {tag}")
    # Version patterns may capture a suffix of a compound upstream tag.
    # Match the previous jq capture behavior and let the config supply anchors.
    match = compile_pattern(app["version_regex"]).search(tag)
    if not match:
        raise ValueError(f"Unsupported upstream tag: {tag}")
    version = match.group("version")
    mirror_tag = app["mirror_tag_prefix"] + version
    version_from_tag(mirror_tag, app["mirror_tag_prefix"])
    pattern = compile_pattern(app["upstream_asset_regex"])
    candidates = [
        asset for asset in release.get("assets", []) if pattern.fullmatch(asset["name"])
    ]
    preferred = app.get("preferred_upstream_asset_regex")
    if preferred:
        preferred_assets = [
            asset
            for asset in candidates
            if compile_pattern(preferred).fullmatch(asset["name"])
        ]
        candidates = preferred_assets or candidates
    if len(candidates) != 1:
        raise ValueError(
            f"Expected exactly one supported IPA for {tag}; found {len(candidates)}"
        )
    asset = candidates[0]
    output = app["output_name"].format(
        version=version, asset_name=asset["name"], build_version=build_version
    )
    if not re.fullmatch(r"[A-Za-z0-9_.+-]+\.ipa", output):
        raise ValueError(f"Unsafe IPA filename: {output}")
    if not re.fullmatch(app["mirror_asset_regex"], output):
        raise ValueError(
            f"Mirrored filename does not match mirror_asset_regex: {output}"
        )
    # Check the updater can derive the version metadata before publishing.
    mirrored_release = {
        "tag_name": mirror_tag,
        "body": f"Upstream asset: `{asset['name']}`",
    }
    mirrored_asset = {"name": output}
    display_version(mirrored_release, mirrored_asset, app)
    if (
        build_version
        and app_build_version(mirrored_release, mirrored_asset, app) != build_version
    ):
        raise ValueError("Mirrored filename does not encode the upstream buildVersion")
    return {
        "available": "true",
        "tag": tag,
        "version": version,
        "asset_url": asset["browser_download_url"],
        "asset_name": asset["name"],
        "mirror_tag": mirror_tag,
        "output_name": output,
        "notes": release.get("body") or "",
    }


def select_source_release(
    source: dict[str, Any], app: dict[str, Any]
) -> dict[str, str]:
    entries = [
        entry for entry in source["apps"] if entry["bundleIdentifier"] == app["app_id"]
    ]
    if len(entries) != 1 or not entries[0].get("versions"):
        raise ValueError(f"Expected one upstream app with versions for {app['app_id']}")
    latest = entries[0]["versions"][0]
    build = latest["buildVersion"]
    if not isinstance(build, str) or not re.fullmatch(r"[1-9][0-9]*", build):
        raise ValueError("Upstream source must declare a positive numeric buildVersion")

    asset_url = latest["downloadURL"]
    prefix = f"https://github.com/{app['repo_url']}/releases/download/"
    match = re.fullmatch(re.escape(prefix) + r"([\w.-]+)/([\w.+-]+\.ipa)", asset_url)
    if not match:
        raise ValueError(
            "Upstream source IPA must be a release asset in the configured repository"
        )
    tag, asset_name = match.groups()
    selected = select_release(
        {
            "tag_name": tag,
            "body": latest.get("localizedDescription"),
            "assets": [{"name": asset_name, "browser_download_url": asset_url}],
        },
        app,
        build_version=build,
    )
    if latest["version"] != selected["version"]:
        raise ValueError("Upstream source version does not match its release tag")
    return selected


def fetch_source_release(app: dict[str, Any]) -> dict[str, str]:
    with urlopen(app["upstream_source_url"], timeout=30) as response:
        return select_source_release(json.load(response), app)


def select_latest_release(
    releases: list[dict[str, Any]], app: dict[str, Any]
) -> dict[str, str]:
    pattern = compile_pattern(app["upstream_tag_regex"])
    candidates = [
        release
        for release in releases
        if not release.get("draft")
        and (not release.get("prerelease") or app.get("include_prereleases", False))
        and pattern.fullmatch(release.get("tag_name", ""))
    ]
    if not candidates:
        if app.get("allow_missing_release", False):
            return {"available": "false"}
        raise ValueError(f"No stable upstream release for {app['app_name']}")
    latest = max(candidates, key=lambda release: release.get("published_at", ""))
    return select_release(latest, app)


def check_release(repository: str, tag: str, output_name: str) -> dict[str, str]:
    response = subprocess.run(
        ["gh", "api", f"repos/{repository}/releases/tags/{quote(tag, safe='')}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if response.returncode:
        if "(HTTP 404)" in response.stderr:
            return {"release_exists": "false", "should_mirror": "true"}
        raise RuntimeError(
            f"Could not check mirrored release: {response.stderr.strip()}"
        )
    release = json.loads(response.stdout)
    if release.get("draft") or release.get("prerelease"):
        raise ValueError(f"Existing mirror {tag} is not a published stable release")
    complete = any(
        asset["name"] == output_name
        and asset.get("size", 0) > 0
        and asset.get("state") == "uploaded"
        for asset in release.get("assets", [])
    )
    return {"release_exists": "true", "should_mirror": "false" if complete else "true"}


def write_outputs(values: dict[str, str]) -> None:
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for key, value in values.items():
            delimiter = f"OUTPUT_{uuid.uuid4().hex}"
            output.write(f"{key}<<{delimiter}\n{value}\n{delimiter}\n")


def fetch_upstream_releases(endpoint: str, *, paginate: bool) -> Any:
    command = ["gh", "api"]
    if paginate:
        command.extend(["--paginate", "--slurp"])
    response = subprocess.run(
        [*command, endpoint], capture_output=True, text=True, encoding="utf-8"
    )
    if response.returncode:
        raise RuntimeError(
            f"Could not fetch upstream releases from {endpoint}: "
            f"{response.stderr.strip() or f'gh exited with {response.returncode}'}"
        )
    return json.loads(response.stdout)


def plan_mirrors(config: dict[str, Any], repository: str) -> list[dict[str, Any]]:
    """Allocate build runners only for missing or incomplete mirrors."""
    pending = []
    upstream_streams: dict[str, list[dict[str, Any]]] = {}
    for key, app in config["apps"].items():
        if not app.get("updates_enabled", True):
            continue
        endpoint = f"repos/{app['repo_url']}/releases"
        if app.get("upstream_source_url"):
            selected = fetch_source_release(app)
        elif app.get("upstream_tag_regex"):
            if endpoint not in upstream_streams:
                pages = fetch_upstream_releases(
                    endpoint + "?per_page=100", paginate=True
                )
                upstream_streams[endpoint] = [
                    release for page in pages for release in page
                ]
            selected = select_latest_release(upstream_streams[endpoint], app)
        else:
            release = fetch_upstream_releases(endpoint + "/latest", paginate=False)
            selected = select_release(release, app)
        if selected["available"] == "false":
            print(f"{key}: no matching upstream release")
            continue
        checked = check_release(
            repository, selected["mirror_tag"], selected["output_name"]
        )
        if checked["should_mirror"] == "true":
            pending.append({**app, "key": key})
            print(f"{key}: mirror needed")
        else:
            print(f"{key}: already mirrored")
    return pending


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("select", "check", "plan"))
    args = parser.parse_args()
    if args.command == "plan":
        config = load_json(Path("config.json"))
        validate_config(config)
        pending = plan_mirrors(config, os.environ["GITHUB_REPOSITORY"])
        write_outputs(
            {"matrix": json.dumps(pending), "has_work": str(bool(pending)).lower()}
        )
        return
    if args.command == "select":
        config = load_json(Path("config.json"))
        validate_config(config)
        app = config["apps"][os.environ["APP_KEY"]]
        if app.get("upstream_source_url"):
            values = fetch_source_release(app)
        else:
            release = json.load(sys.stdin)
            values = (
                select_latest_release(release, app)
                if isinstance(release, list)
                else select_release(release, app)
            )
    else:
        values = check_release(
            os.environ["GITHUB_REPOSITORY"],
            os.environ["MIRROR_TAG"],
            os.environ["OUTPUT_NAME"],
        )
    write_outputs(values)


if __name__ == "__main__":
    main()
