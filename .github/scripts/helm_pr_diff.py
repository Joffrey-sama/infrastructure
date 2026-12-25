#!/usr/bin/env python3
"""Render mock Helm diffs between base and head and fetch upstream release notes."""

from __future__ import annotations

import difflib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

MARKER = "<!-- helm-pr-diff -->"
MAX_DIFF_LINES = 250
MAX_NOTES_CHARS = 2500

# Explicit overrides for images whose GitHub repo differs from the registry path.
IMAGE_REPO_MAP = {
    "docker.io/rclone/rclone": "rclone/rclone",
    "docker.io/binwiederhier/ntfy": "binwiederhier/ntfy",
    "docker.io/grafana/grafana": "grafana/grafana",
    "docker.io/grafana/alloy": "grafana/alloy",
    "docker.io/greptime/greptimedb": "GreptimeTeam/greptimedb",
    "registry.k8s.io/kube-state-metrics/kube-state-metrics": "kubernetes/kube-state-metrics",
    "quay.io/prometheus/blackbox-exporter": "prometheus/blackbox_exporter",
    "docker.io/sstarcher/helm-exporter": "sstarcher/helm-exporter",
    "ghcr.io/home-assistant/home-assistant": "home-assistant/core",
    "koenkk/zigbee2mqtt": "Koenkk/zigbee2mqtt",
    "adguard/adguardhome": "AdguardTeam/AdGuardHome",
    "qmcgaw/gluetun": "qdm12/gluetun",
    "eclipse-mosquitto": "eclipse-mosquitto/mosquitto",
    "nicolaka/netshoot": "nicolaka/netshoot",
}


def run(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run a subprocess and return the completed process."""
    return subprocess.run(cmd, cwd=cwd, text=True, capture_output=True, check=False)


def render_chart(repo_root: Path, chart_name: str) -> str | None:
    """Build dependencies and render a chart with optional mock CI values."""
    repo_root = repo_root.resolve()
    chart_dir = repo_root / "kubernetes" / "charts" / chart_name
    if not (chart_dir / "Chart.yaml").is_file():
        return None

    servarr_dir = repo_root / "kubernetes" / "charts" / "servarr"
    if chart_name == "media-automation" and servarr_dir.is_dir():
        run(["helm", "dependency", "build", str(servarr_dir)], cwd=repo_root)

    dep_res = run(["helm", "dependency", "build", str(chart_dir)], cwd=repo_root)
    if dep_res.returncode != 0:
        return f"# helm dependency build failed:\n{dep_res.stderr}"

    cmd = ["helm", "template", "ci-preview", str(chart_dir)]
    mock_values = repo_root / ".github" / "ci" / "helm-values" / f"{chart_name}.yaml"
    if mock_values.is_file():
        cmd.extend(["-f", str(mock_values)])

    res = run(cmd, cwd=repo_root)
    if res.returncode != 0:
        return f"# helm template failed:\n{res.stderr}"
    return res.stdout


def extract_images(manifest: str) -> dict[str, set[str]]:
    """Extract container image repository -> tags mapping from rendered YAML."""
    images: dict[str, set[str]] = {}
    for match in re.finditer(r'^\s*image:\s*["\']?([^"\'\s]+)["\']?\s*$', manifest, re.MULTILINE):
        raw = match.group(1)
        if "@" in raw:
            raw = raw.split("@", 1)[0]
        if ":" not in raw:
            continue
        repo, tag = raw.rsplit(":", 1)
        images.setdefault(repo, set()).add(tag)
    return images


def resolve_github_repo(image_repo: str) -> str | None:
    """Map a container image repository to an owner/repo on GitHub."""
    if image_repo in IMAGE_REPO_MAP:
        return IMAGE_REPO_MAP[image_repo]
    if image_repo.startswith("ghcr.io/"):
        parts = image_repo[len("ghcr.io/") :].split("/")
        if len(parts) >= 2:
            return f"{parts[0]}/{parts[1]}"
    if image_repo.startswith("docker.io/"):
        parts = image_repo[len("docker.io/") :].split("/")
        if len(parts) == 2 and parts[0] != "library":
            return f"{parts[0]}/{parts[1]}"
    elif "/" in image_repo and "." not in image_repo.split("/", 1)[0]:
        parts = image_repo.split("/")
        if len(parts) == 2:
            return f"{parts[0]}/{parts[1]}"
    return None


def fetch_release_notes(gh_repo: str, tag: str, token: str | None) -> tuple[str, str] | None:
    """Fetch GitHub release (url, body) for a tag, trying common tag variants."""
    clean = tag.removeprefix("release-")
    candidates = list(dict.fromkeys([tag, clean, f"v{clean.lstrip('v')}", clean.lstrip("v")]))
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "helm-pr-diff"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    for cand in candidates:
        url = f"https://api.github.com/repos/{gh_repo}/releases/tags/{cand}"
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                body = (data.get("body") or "").strip()
                # Strip GitHub @mentions completely so public PR comments never ping upstream contributors.
                body = re.sub(r"(?<![\w/])@[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?", "", body)
                html_url = data.get("html_url") or ""
                if len(body) > MAX_NOTES_CHARS:
                    body = body[:MAX_NOTES_CHARS] + "\n\n... *(truncated)*"
                return html_url, body
        except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError):
            continue
    return None


def sort_yaml_documents(manifest: str) -> str:
    """Sort rendered Kubernetes YAML documents canonically to avoid map-order diff noise."""
    if manifest.startswith("# helm "):
        return manifest
    raw_docs = re.split(r"(?m)^---\s*$", manifest)
    docs: list[tuple[tuple[str, str, str, str, str], str]] = []
    for raw in raw_docs:
        doc = raw.strip("\n")
        if not doc.strip():
            continue
        api = re.search(r"(?m)^apiVersion:\s*(\S+)", doc)
        kind = re.search(r"(?m)^kind:\s*(\S+)", doc)
        meta_match = re.search(r"(?m)^metadata:\s*\n((?:[ \t]+.*\n?)*)", doc)
        meta_block = meta_match.group(1) if meta_match else ""
        ns = re.search(r"(?m)^[ \t]{2}namespace:\s*['\"]?([^'\"\s]+)", meta_block)
        name = re.search(r"(?m)^[ \t]{2}name:\s*['\"]?([^'\"\s]+)", meta_block)
        src = re.search(r"(?m)^#\s*Source:\s*(.+)$", doc)
        key = (
            api.group(1) if api else "",
            kind.group(1) if kind else "",
            ns.group(1) if ns else "",
            name.group(1) if name else "",
            src.group(1).strip() if src else "",
        )
        normalized = "\n".join(line.rstrip() for line in doc.splitlines())
        docs.append((key, normalized))
    docs.sort(key=lambda item: item[0])
    return "\n---\n".join(doc for _, doc in docs)


def main() -> int:
    if len(sys.argv) < 5:
        print("Usage: helm_pr_diff.py <base_dir> <head_dir> <output_md> <chart1> [chart2...]")
        return 1

    base_dir = Path(sys.argv[1])
    head_dir = Path(sys.argv[2])
    output_md = Path(sys.argv[3])
    charts = [c for arg in sys.argv[4:] for c in arg.split() if c]
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")

    lines: list[str] = [MARKER, "## 🔍 Mock Helm Manifest Diff & Upstream Release Notes", ""]
    changed_images: dict[str, tuple[str, str]] = {}

    for chart in charts:
        base_yaml = sort_yaml_documents(render_chart(base_dir, chart) or "")
        head_yaml = sort_yaml_documents(render_chart(head_dir, chart) or "")

        base_imgs = extract_images(base_yaml)
        head_imgs = extract_images(head_yaml)
        for repo, new_tags in head_imgs.items():
            old_tags = base_imgs.get(repo, set())
            if old_tags != new_tags:
                old_str = ", ".join(sorted(old_tags)) or "(none)"
                new_str = ", ".join(sorted(new_tags)) or "(removed)"
                changed_images[repo] = (old_str, new_str)

        diff = list(
            difflib.unified_diff(
                base_yaml.splitlines(),
                head_yaml.splitlines(),
                fromfile=f"base/{chart}",
                tofile=f"head/{chart}",
                lineterm="",
            )
        )
        if not diff:
            lines.append(f"- **`{chart}`**: No manifest diff under mock CI values.")
            continue

        truncated = len(diff) > MAX_DIFF_LINES
        shown = diff[:MAX_DIFF_LINES]
        lines.append(f"<details><summary><code>{chart}</code> — {len(diff)} diff lines</summary>\n")
        lines.append("```diff")
        lines.extend(shown)
        if truncated:
            lines.append(f"... ({len(diff) - MAX_DIFF_LINES} more lines truncated)")
        lines.append("```\n</details>\n")

    lines.extend(["", "### 📦 Changed Images & Upstream Release Notes", ""])
    if not changed_images:
        lines.append("_No container image tag changes detected in rendered manifests._")
    else:
        for repo, (old_tag, new_tag) in sorted(changed_images.items()):
            lines.append(f"- **`{repo}`**: `{old_tag}` → `{new_tag}`")
            gh_repo = resolve_github_repo(repo)
            if gh_repo and new_tag != "(removed)":
                primary_tag = new_tag.split(", ")[0]
                notes = fetch_release_notes(gh_repo, primary_tag, token)
                if notes:
                    html_url, body = notes
                    lines.append(f"  - Upstream: [{gh_repo}]({html_url})")
                    if body:
                        lines.append(f"  <details><summary>Release notes ({primary_tag})</summary>\n\n{body}\n\n  </details>")

    output_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
