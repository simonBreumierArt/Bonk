"""Publish a new Bonk version to the extension repository.

    python tools/release.py [patch|minor|major|X.Y.Z] [--dry-run] [--no-push]

Steps: bump ``version`` in blender_manifest.toml, build Bonk.zip with Blender's
extension builder, validate it, regenerate index.json, then commit, tag ``vX.Y.Z``
and push. ``--dry-run`` builds and validates into a temporary folder and changes
nothing. Set the BLENDER environment variable if ``blender`` is not on the PATH.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MANIFEST = REPO / "blender_manifest.toml"
ARCHIVE = REPO / "Bonk.zip"
INDEX = REPO / "index.json"
VERSION_LINE = re.compile(r'^version\s*=\s*"(\d+)\.(\d+)\.(\d+)"', re.MULTILINE)
WINDOWS_BLENDER = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Blender Foundation"


class ReleaseError(Exception):
    pass


def run(cmd, cwd=REPO, capture=False):
    result = subprocess.run(cmd, cwd=cwd, text=True, capture_output=True)
    if result.returncode != 0:
        raise ReleaseError(f"Command failed: {' '.join(map(str, cmd))}\n{result.stdout}{result.stderr}")
    return result.stdout.strip() if capture else None


def git(*args, capture=True):
    return run(["git", *args], capture=capture)


def find_blender():
    candidates = [os.environ.get("BLENDER"), shutil.which("blender")]
    if WINDOWS_BLENDER.is_dir():  # newest installed version first
        candidates += [str(p / "blender.exe") for p in sorted(WINDOWS_BLENDER.iterdir(), reverse=True)]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return candidate
    raise ReleaseError("Blender not found: add it to the PATH or set the BLENDER variable.")


def parse(version):
    return tuple(int(x) for x in version.split("."))


def current_versions():
    match = VERSION_LINE.search(MANIFEST.read_text(encoding="utf-8"))
    if not match:
        raise ReleaseError("No 'version = \"X.Y.Z\"' line in blender_manifest.toml")
    manifest = tuple(int(x) for x in match.groups())
    tags = [parse(t[1:]) for t in git("tag", "--list", "v*").split()
            if re.fullmatch(r"v\d+\.\d+\.\d+", t)]
    return manifest, max(tags, default=(0, 0, 0))


def next_version(bump, manifest, latest_tag):
    if re.fullmatch(r"\d+\.\d+\.\d+", bump):
        new = parse(bump)
    else:
        major, minor, patch = max(manifest, latest_tag)
        new = {"major": (major + 1, 0, 0), "minor": (major, minor + 1, 0),
               "patch": (major, minor, patch + 1)}[bump]
    if new <= latest_tag:
        raise ReleaseError(f"{'.'.join(map(str, new))} is not newer than tag v{'.'.join(map(str, latest_tag))}")
    return ".".join(map(str, new))


def write_version(version):
    text = MANIFEST.read_text(encoding="utf-8")
    MANIFEST.write_text(VERSION_LINE.sub(f'version = "{version}"', text, count=1), encoding="utf-8")


def build(blender, source_dir, out_dir):
    """Build and validate the archive, then generate index.json next to it."""
    archive = Path(out_dir) / ARCHIVE.name
    run([blender, "--factory-startup", "--command", "extension", "build",
         "--source-dir", str(source_dir), "--output-filepath", str(archive)])
    run([blender, "--factory-startup", "--command", "extension", "validate", str(archive)])
    run([blender, "--factory-startup", "--command", "extension", "server-generate",
         "--repo-dir", str(out_dir)])
    return archive


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("bump", nargs="?", default="patch",
                        help="patch (default), minor, major, or an explicit X.Y.Z")
    parser.add_argument("--dry-run", action="store_true", help="build and validate only, change nothing")
    parser.add_argument("--no-push", action="store_true", help="commit and tag, but do not push")
    args = parser.parse_args()
    if args.bump not in ("patch", "minor", "major") and not re.fullmatch(r"\d+\.\d+\.\d+", args.bump):
        parser.error("bump must be patch, minor, major or X.Y.Z")

    blender = find_blender()
    if not args.dry_run:
        if git("status", "--porcelain"):
            raise ReleaseError("Uncommitted changes: commit or stash them first, "
                               "so the release matches a commit.")
        try:
            git("fetch", "--tags", "--quiet")
        except ReleaseError:
            print("warning: could not fetch tags from the remote, using local tags")

    manifest, latest_tag = current_versions()
    version = next_version(args.bump, manifest, latest_tag)
    print(f"Bonk {'.'.join(map(str, manifest))} -> {version}  (Blender: {blender})")

    if args.dry_run:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "src"
            shutil.copytree(REPO, src, ignore=shutil.ignore_patterns(".git", "__pycache__", "*.zip"))
            text = (src / MANIFEST.name).read_text(encoding="utf-8")
            (src / MANIFEST.name).write_text(VERSION_LINE.sub(f'version = "{version}"', text, count=1),
                                             encoding="utf-8")
            out = Path(tmp) / "out"
            out.mkdir()
            archive = build(blender, src, out)
            index = (out / INDEX.name).read_text(encoding="utf-8")
            import zipfile
            with zipfile.ZipFile(archive) as zf:
                names = sorted(zf.namelist())
            print(f"Dry run OK: {archive.name} {archive.stat().st_size} bytes, {len(names)} files")
            print("  " + "\n  ".join(names))
            print(index)
        return

    try:
        write_version(version)
        with tempfile.TemporaryDirectory() as tmp:
            archive = build(blender, REPO, tmp)
            shutil.copyfile(archive, ARCHIVE)
            index = Path(tmp) / INDEX.name
            # archive_url is relative ("./Bonk.zip"), so the index works from the repo root.
            shutil.copyfile(index, INDEX)
        git("add", MANIFEST.name, ARCHIVE.name, INDEX.name)
        git("commit", "-m", f"Release v{version}")
    except BaseException:
        # Nothing committed: put the files back as they were.
        git("checkout", "--", MANIFEST.name, ARCHIVE.name, INDEX.name)
        git("reset", "--quiet")
        raise

    git("tag", "-a", f"v{version}", "-m", f"Bonk {version}")
    if args.no_push:
        print(f"Released v{version} locally. Push with: git push --follow-tags")
        return
    git("push", "--follow-tags", capture=False)
    print(f"Released and pushed v{version}.")


if __name__ == "__main__":
    try:
        main()
    except ReleaseError as err:
        print(f"Release failed: {err}", file=sys.stderr)
        sys.exit(1)
