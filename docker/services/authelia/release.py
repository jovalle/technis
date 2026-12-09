"""Build and publish each stable Authelia release supported by the Technis patch."""

import json
import os
import re
import subprocess
import sys

UPSTREAM = "ghcr.io/authelia/authelia"
FIRST_VERSION = (4, 39, 28)
DOCKERFILE = "docker/services/authelia/Dockerfile"
STABLE_TAG = re.compile(r"v((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))")


def version_number(version):
    return tuple(map(int, version.split(".")))


def versions(releases):
    tags = set()
    for release in releases:
        match = STABLE_TAG.fullmatch(release["tag_name"])
        if match and not release.get("draft") and not release.get("prerelease"):
            version = match[1]
            if version_number(version) >= FIRST_VERSION:
                tags.add(version)
    return sorted(tags, key=version_number)


def output(*command):
    return subprocess.check_output(command, text=True).strip()


def manifest(reference, *, missing_ok=False):
    result = subprocess.run(
        ["docker", "buildx", "imagetools", "inspect", "--format", "{{.Manifest.Digest}}", reference],
        text=True, capture_output=True,
    )
    if result.returncode == 0:
        digest = result.stdout.strip()
        if re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            return digest
        raise RuntimeError(f"Invalid manifest digest for {reference}")
    # GHCR returns 403 for token requests before the package exists.
    if missing_ok and (
        result.stderr.strip() == f"ERROR: {reference}: not found"
        or ("failed to fetch" in result.stderr and "ghcr.io/token?" in result.stderr
            and "403 Forbidden" in result.stderr)
    ):
        return None
    raise RuntimeError(result.stderr.strip())


def tag_digest(image, tag, digest):
    subprocess.run(
        ["docker", "buildx", "imagetools", "create", "--prefer-index=false",
         "--tag", f"{image}:{tag}", f"{image}@{digest}"],
        check=True,
    )


def publish(image, version, *, rebuild=False):
    reference = f"{image}:{version}"
    digest = manifest(reference, missing_ok=True)
    if digest and not rebuild:
        return digest
    tag = f"v{version}"
    ref = output("gh", "api", f"repos/authelia/authelia/git/ref/tags/{tag}", "--jq", ".object | [.type,.sha] | @tsv")
    kind, commit = ref.split("\t")
    while kind == "tag":
        ref = output("gh", "api", f"repos/authelia/authelia/git/tags/{commit}", "--jq", ".object | [.type,.sha] | @tsv")
        kind, commit = ref.split("\t")
    if kind != "commit" or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise RuntimeError(f"Invalid upstream commit for {tag}")
    base = f"{UPSTREAM}@{manifest(f'{UPSTREAM}:{version}')}"
    subprocess.run(
        ["docker", "build", "--platform=linux/amd64", "--pull", "--file", DOCKERFILE,
         "--build-arg", f"AUTHELIA_BASE={base}", "--build-arg", f"AUTHELIA_TAG={tag}",
         "--build-arg", f"AUTHELIA_COMMIT={commit}", "--label", f"org.opencontainers.image.version={version}",
         "--label", f"org.opencontainers.image.source=https://github.com/{os.environ['GITHUB_REPOSITORY']}",
         "--label", f"io.technis.authelia.build={os.environ['GITHUB_RUN_ID']}.{os.environ['GITHUB_RUN_ATTEMPT']}",
         "--tag", reference, "."],
        check=True,
    )
    subprocess.run(["bash", "docker/services/authelia/smoke.sh", reference], check=True)
    if digest:
        tag_digest(image, f"{version}-{digest.replace(':', '-')}", digest)
    subprocess.run(["docker", "push", reference], check=True)
    return manifest(reference)


def main(image, *, rebuild_latest=False):
    pages = json.loads(output("gh", "api", "--paginate", "--slurp",
                              "repos/authelia/authelia/releases?per_page=100"))
    candidates = versions(release for page in pages for release in page)
    if not candidates:
        raise RuntimeError("No supported stable Authelia releases found")
    latest = None
    failures = []
    for version in candidates:
        latest = None
        print(f"Checking Authelia {version}", flush=True)
        try:
            latest = publish(image, version, rebuild=rebuild_latest and version == candidates[-1])
        except (RuntimeError, subprocess.CalledProcessError) as error:
            print(f"::error::Authelia {version} failed: {error}", file=sys.stderr, flush=True)
            failures.append(version)
    if latest and latest != manifest(f"{image}:stable", missing_ok=True):
        tag_digest(image, "stable", latest)
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], rebuild_latest=os.environ.get("REBUILD_LATEST") == "true"))
