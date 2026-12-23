#!/usr/bin/env python3
"""Report when the BookStack we pin has fallen behind the upstream release.

The landing page promises that we handle security updates. The image tag in
ops/provisioner/tenant.py is pinned and nothing ever bumps it, so until this
check existed nobody would have noticed a security release going by. This does
not upgrade anything — it only tells us, daily, that there is something to do.

Read-only towards BookStack, no credentials. Exits 1 when upstream is ahead of
the pin. A security release older than seven days that is not installed also gets
one line on the agent board, once per release.
"""
import datetime
import json
import pathlib
import re
import subprocess
import sys
import time
import urllib.request

TENANT = pathlib.Path(__file__).resolve().parent / "provisioner" / "tenant.py"
LATEST = "https://api.github.com/repos/BookStackApp/BookStack/releases/latest"
TAGS = ("https://hub.docker.com/v2/repositories/linuxserver/bookstack/tags"
        "?page_size=100&ordering=last_updated")
RELEASES = "https://api.github.com/repos/BookStackApp/BookStack/releases?per_page=30"
REPORTED = pathlib.Path("/home/flori/ventures2/bookstack/tenants/.bookstack-security-reported")
BOARD = "/home/flori/bin/agent-board"
GRACE = 7 * 86400


def pinned(source):
    """The BookStack version we run, without the linuxserver build suffix."""
    match = re.search(r"bookstack:(v[0-9][^'\"\s-]*)(-ls\d+)?", source)
    if not match:
        sys.exit("FEHLER: kein Image-Tag in tenant.py gefunden")
    return match.group(1), (match.group(2) or "").lstrip("-")


def upstream():
    request = urllib.request.Request(
        LATEST, headers={"Accept": "application/vnd.github+json", "User-Agent": "bookhost-version-check"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def newest_build(version):
    """Highest linuxserver build number published for this BookStack version.

    linuxserver rebuilds the image when its base picks up security fixes, and
    those rebuilds keep the BookStack version and raise the -lsN suffix. A check
    that only compares the upstream release would call us current while we sit
    on a base image with known holes.
    """
    request = urllib.request.Request(TAGS, headers={"User-Agent": "bookhost-version-check"})
    with urllib.request.urlopen(request, timeout=20) as response:
        tags = json.load(response).get("results", [])
    builds = []
    for tag in tags:
        match = re.fullmatch(re.escape(version) + r"-ls(\d+)", tag.get("name", ""))
        if match:
            builds.append(int(match.group(1)))
    return max(builds) if builds else None


def parts(tag):
    return [int(n) for n in re.findall(r"\d+", tag)]


def running_versions():
    """BookStack versions of the live workspaces; empty when docker cannot be asked."""
    try:
        out = subprocess.run(["sudo", "-n", "docker", "ps", "--format", "{{.Names}} {{.Image}}"],
                             capture_output=True, text=True, timeout=30, check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return re.findall(r"^wissen-(?!restore-)\S+-bookstack-1 \S*bookstack:(v[0-9.]+)", out, re.M)


def overdue_security(releases, installed, now):
    """(newest overdue tag, its publication day) for security releases not installed."""
    overdue = []
    for release in releases:
        tag, published = release.get("tag_name") or "", release.get("published_at") or ""
        if release.get("draft") or release.get("prerelease") or not published:
            continue
        if "security release" not in (release.get("body") or "").lower() or parts(tag) <= parts(installed):
            continue
        stamp = datetime.datetime.fromisoformat(published.replace("Z", "+00:00")).timestamp()
        if now - stamp > GRACE:
            overdue.append((parts(tag), tag, published[:10]))
    return max(overdue)[1:] if overdue else None


def report_overdue(pin):
    """One board line to the deputy CoS per overdue security release."""
    installed = min([pin, *running_versions()], key=parts)
    request = urllib.request.Request(
        RELEASES, headers={"Accept": "application/vnd.github+json", "User-Agent": "bookhost-version-check"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        found = overdue_security(json.load(response), installed, time.time())
    if not found or (REPORTED.exists() and REPORTED.read_text().strip() == found[0]):
        return
    line = ("BookHost: BookStack security release %s (%s) is more than 7 days old and not installed; "
            "installed: %s. Rehearse with ops/provisioner/upgrade-rehearsal.sh, then update."
            % (found[0], found[1], installed))
    subprocess.run([BOARD, "--as", "bookhost-version-check", "post", "22", line,
                    "--to", "cos-deputy-opus", "--kind", "warning"],
                   check=True, capture_output=True, timeout=60)
    REPORTED.write_text(found[0] + "\n")
    print("  Board: %s an cos-deputy-opus gemeldet." % found[0])


def main():
    version, build = pinned(TENANT.read_text())
    release = upstream()
    latest = release.get("tag_name") or ""
    print("gepinnt: %s (linuxserver-Build %s) | aktuell: %s vom %s"
          % (version, build or "?", latest, (release.get("published_at") or "")[:10]))
    try:
        report_overdue(version)
    except Exception as exc:  # the verdict below must still be written
        print("  Hinweis: Board-Meldung nicht moeglich (%s)." % type(exc).__name__)
    if parts(latest) > parts(version):
        print("  ZURUECK: upstream ist weiter. Release: " + (release.get("html_url") or LATEST))
        return 1
    if parts(latest) < parts(version):
        print("  Hinweis: wir sind neuer als das letzte Release — Vorabversion?")
        return 0
    published = newest_build(version)
    if published is None:
        print("  Hinweis: kein linuxserver-Build fuer diese Version gefunden — Build ungeprueft.")
    elif build.isdigit() and published > int(build):
        print("  ZURUECK: linuxserver-Build ls%d ist neuer als unser ls%s "
              "(Basisabbild-Flicken)." % (published, build))
        return 1
    print("OK: wir fahren die aktuelle BookStack-Version und den aktuellen Build.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
