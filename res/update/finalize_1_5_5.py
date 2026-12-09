#!/usr/bin/env python3
"""Sign exact-source fork release assets after the build; never replace published metadata."""
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from check_fork_update_key import main as check_key

REPO = "dk-asabrag/rustdesk"
KEY_ID = "dk-asabrag-2026-ed25519-main"
PACKAGE_ID = "rustdesk.dk-asabrag"


def api(path):
    return json.loads(subprocess.check_output(["gh", "api", path], text=True))


def release_for_tag(tag):
    matches = []
    page = 1
    while True:
        releases = api(f"repos/{REPO}/releases?per_page=100&page={page}")
        matches.extend(release for release in releases if release["tag_name"] == tag)
        if len(releases) < 100:
            break
        page += 1
    if len(matches) != 1:
        raise SystemExit("expected exactly one release with this pending tag")
    return api(f"repos/{REPO}/releases/{matches[0]['id']}")


def main():
    if os.environ.get("GITHUB_REPOSITORY") != REPO:
        raise SystemExit("unexpected repository")
    draft_tag, version, sha = "staging-1.5.5-upstream", "1.5.5", "f465476ddbe945b11239a5dbfe04609b11fa7872"
    tag = version
    if not re.fullmatch(r"v?[0-9]+\.[0-9]+\.[0-9]+", tag) or tag.removeprefix("v") != version:
        raise SystemExit("fork automatic updates require a stable tag matching the client version")
    check_key()
    release = release_for_tag(draft_tag)
    if release["tag_name"] != draft_tag or not release["draft"] or release["target_commitish"] != sha:
        raise SystemExit("expected an unpublished draft at the exact built commit")
    assets = release["assets"]
    if any(a["name"] in ("rustdesk-update.json", "rustdesk-update.json.sig") for a in assets):
        raise SystemExit("update metadata already staged; use a new release tag instead of replacing it")
    run = api(f"repos/{REPO}/actions/runs/{48295508154}")
    if run["head_sha"] != sha or run["head_branch"] != "sync/upstream-1.5.5" or run["status"] != "completed":
        raise SystemExit("workflow source changed")
    jobs = api(f"repos/{REPO}/actions/runs/48295508154/jobs?per_page=100")["jobs"]
    required_jobs = {"build / i686-pc-windows-msvc (windows-2022)", "build / aarch64-pc-windows-msvc",
                     "build / x86_64-pc-windows-msvc", "build / publish_unsigned",
                     "build / aarch64-apple-darwin", "build / x86_64-apple-darwin"}
    if not required_jobs <= {j["name"] for j in jobs if j["conclusion"] == "success"}:
        raise SystemExit("Required original build jobs did not succeed")
    releases = api(f"repos/{REPO}/releases?per_page=100")
    if any(r["tag_name"] == version for r in releases):
        raise SystemExit("Target release already exists")
    refs = api(f"repos/{REPO}/git/matching-refs/tags/{version}")
    if any(r["ref"] == f"refs/tags/{version}" for r in refs):
        raise SystemExit("Target tag already exists")
    created = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
    specs = [
        ("windows", "x86_64", "exe", f"rustdesk-{version}-x86_64.exe"),
        ("windows", "x86_64", "msi", f"rustdesk-{version}-x86_64.msi"),
        ("windows", "aarch64", "exe", f"rustdesk-{version}-aarch64.exe"),
        ("windows", "aarch64", "msi", f"rustdesk-{version}-aarch64.msi"),
        ("windows", "x86", "exe", f"rustdesk-{version}-x86-sciter.exe"),
    ]
    for arch in ("aarch64", "x86_64"):
        name = f"rustdesk-{version}-{arch}.dmg"
        if any(a["name"] == name for a in assets):
            specs.append(("macos", arch, "dmg", name))
    directory = Path("fork-update-artifacts")
    directory.mkdir(exist_ok=True)
    sign_args, verify_args = [], []
    if len({a["name"] for a in assets}) != len(assets):
        raise SystemExit("Duplicate asset names on the draft")
    for platform, arch, kind, name in specs:
        matches = [a for a in assets if a["name"] == name]
        if len(matches) != 1:
            raise SystemExit(f"required update asset missing: {name}")
        asset = matches[0]
        digest = asset.get("digest", "")
        if asset["state"] != "uploaded" or asset["size"] <= 0 or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise SystemExit(f"unverified release asset: {name}")
        if datetime.fromisoformat(asset["created_at"].replace("Z", "+00:00")) < created:
            raise SystemExit(f"refusing an old release asset: {name}")
        path = directory / name
        with path.open("wb") as output:
            subprocess.run(["gh", "api", f"repos/{REPO}/releases/assets/{asset['id']}",
                            "--header", "Accept: application/octet-stream"], stdout=output, check=True)
        with path.open("rb") as downloaded:
            actual_digest = hashlib.file_digest(downloaded, "sha256").hexdigest()
        if path.stat().st_size != asset["size"] or actual_digest != digest[7:]:
            raise SystemExit(f"downloaded asset differs: {name}")
        sign_args.extend(["--artifact", platform, arch, kind, str(path)])
        verify_args.extend(["--artifact", str(path)])
    script = str(Path(__file__).with_name("generate_update_metadata.py"))
    identity = ["--key-id", KEY_ID, "--version", version, "--release-id", tag,
                "--package-id", PACKAGE_ID, "--release-base-url", f"https://github.com/{REPO}/releases/download"]
    metadata, signature = "rustdesk-update.json", "rustdesk-update.json.sig"
    subprocess.run([sys.executable, script, "sign", *identity, *sign_args,
                    "--published-at", run["created_at"], "--metadata-out", metadata,
                    "--signature-out", signature], check=True)
    subprocess.run([sys.executable, script, "verify", *identity, *verify_args,
                    "--metadata", metadata, "--signature", signature], check=True)
    # Publish the manifest last. Clients cannot act on an incomplete signature upload.
    for file in (signature, metadata):
        subprocess.run(["gh", "release", "upload", draft_tag, file, "--repo", REPO], check=True)
    staged = api(f"repos/{REPO}/releases/{release['id']}")
    if not staged["draft"] or staged["target_commitish"] != sha or staged["tag_name"] != draft_tag:
        raise SystemExit("Draft changed after staging metadata")
    unchanged = {(a["id"], a["name"], a["digest"], a["size"]) for a in assets}
    observed = {(a["id"], a["name"], a["digest"], a["size"]) for a in staged["assets"]
                if a["name"] not in (metadata, signature)}
    if unchanged != observed:
        raise SystemExit("Original draft assets changed")
    for name in (metadata, signature):
        matches = [a for a in staged["assets"] if a["name"] == name]
        content = Path(name).read_bytes()
        if len(matches) != 1 or matches[0]["state"] != "uploaded" or matches[0]["size"] != len(content) or (
                matches[0]["digest"] != f"sha256:{hashlib.sha256(content).hexdigest()}"):
            raise SystemExit(f"Uploaded file did not match verified data: {name}")
        remote = subprocess.check_output(["gh", "api", f"repos/{REPO}/releases/assets/{matches[0]['id']}",
                                          "--header", "Accept: application/octet-stream"])
        if content != remote:
            raise SystemExit(f"Re-download differed: {name}")
    print(f"Verified signed update metadata staged for {len(specs)} artifacts.")
    Path("verified-release.json").write_text(json.dumps({
        "id": staged["id"], "target": sha, "tag": draft_tag,
        "assets": sorted([a["id"], a["name"], a["digest"], a["size"]] for a in staged["assets"]),
    }), encoding="utf-8")


if __name__ == "__main__":
    main()
