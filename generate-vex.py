#!/usr/bin/env python3
"""
Generate a CycloneDX 1.6 standalone VEX blueprint from one or more Trivy JSON reports.

Only vulnerabilities with actionable statuses are emitted:
  - "affected"           -> analysis.state = "in_triage"
  - "fix_deferred"       -> analysis.state = "will_not_fix"
  - "end_of_life"        -> analysis.state = "will_not_fix"
  - "under_investigation"-> analysis.state = "in_triage"

The original Trivy status is preserved verbatim in properties[trivy:status].

"fixed" findings are excluded — a fix exists and should simply be applied.
"unknown" and "not_affected" are excluded as they carry no actionable signal
or require an external VEX feed to appear.

The document declares the container image as a CycloneDX component so that
affects[].ref can point to it via a stable bom-ref (the container purl),
without depending on any SBOM serial number.
"""

import argparse
import json
import uuid
from datetime import datetime, timezone

INCLUDED_STATUSES = {"affected", "fix_deferred", "end_of_life", "under_investigation"}

# Maps trivy status -> CycloneDX analysis.state + detail
STATUS_MAP = {
    "affected": (
        "in_triage",
        "Under investigation. No assertion has been made yet.",
    ),
    "under_investigation": (
        "in_triage",
        "Trivy reports this vulnerability as under investigation by the upstream maintainer.",
    ),
    "fix_deferred": (
        "will_not_fix",
        "Debian maintainers have deferred fixing this vulnerability.",
    ),
    "end_of_life": (
        "will_not_fix",
        "The affected package is end-of-life and will not receive a fix.",
    ),
}


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--trivy-report", action="append", required=True,
                   metavar="FILE", dest="trivy_reports",
                   help="Trivy JSON report (--format json). Repeat for multiple arches.")
    p.add_argument("--app", required=True, help="Short app name, e.g. prometheus")
    p.add_argument("--version", required=True, help="Image version, e.g. 3.16.0")
    p.add_argument("--repo-owner", required=True,
                   help="GitHub repository owner, e.g. gardenlinux")
    p.add_argument("--digest", required=True,
                   help="Manifest index digest, e.g. sha256:abc123")
    p.add_argument("--output", required=True, help="Output VEX file path")
    return p.parse_args()


def collect_vulns(trivy_reports):
    """Return a dict of vuln-ID -> {description, severity, source_url, trivy_status, packages}.

    Only includes findings with Status in INCLUDED_STATUSES.
    All affected packages are collected per CVE across all reports and arches.
    Packages are deduplicated by purl so the same package appearing in both arch
    reports is only listed once.
    """
    vulns = {}
    for path in trivy_reports:
        with open(path) as f:
            report = json.load(f)
        for result in report.get("Results", []):
            for vuln in result.get("Vulnerabilities") or []:
                status = vuln.get("Status", "")
                if status not in INCLUDED_STATUSES:
                    continue
                vuln_id = vuln.get("VulnerabilityID", "")
                if not vuln_id:
                    continue

                pkg_purl = (vuln.get("PkgIdentifier") or {}).get("PURL", "")
                pkg = {
                    "purl": pkg_purl,
                    "name": vuln.get("PkgName", ""),
                    "installed_version": vuln.get("InstalledVersion", ""),
                    "fixed_version": vuln.get("FixedVersion", "") or "",
                }

                if vuln_id not in vulns:
                    vulns[vuln_id] = {
                        "description": vuln.get("Description", ""),
                        "severity": vuln.get("Severity", ""),
                        "source_url": vuln.get("PrimaryURL", ""),
                        "trivy_status": status,
                        "packages": {},
                    }

                # deduplicate packages by purl across arches
                key = pkg_purl or pkg["name"]
                vulns[vuln_id]["packages"].setdefault(key, pkg)

    return vulns


def build_vex(app, version, repo_owner, digest, vulns):
    # digest is the immutable identifier; tag is a human-readable qualifier
    image_purl = (
        f"pkg:oci/gl-fips-{app}@{digest}"
        f"?repository_url=ghcr.io/{repo_owner}&tag={version}"
    )
    image_bom_ref = image_purl
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    vulnerabilities = []
    for vuln_id, meta in sorted(vulns.items()):
        cdx_state, detail = STATUS_MAP[meta["trivy_status"]]

        # Container purl is the primary affects ref; package purls follow as evidence
        affects = [{"ref": image_bom_ref}]
        for pkg in sorted(meta["packages"].values(), key=lambda p: p["purl"] or p["name"]):
            pkg_ref = pkg["purl"] or pkg["name"]
            pkg_affect = {
                "ref": pkg_ref,
                "versions": [{"version": pkg["installed_version"], "status": "affected"}],
            }
            if pkg["fixed_version"]:
                pkg_affect["versions"].append({"version": pkg["fixed_version"], "status": "unaffected"})
            affects.append(pkg_affect)

        entry = {
            "bom-ref": vuln_id,
            "id": vuln_id,
            "analysis": {
                "state": cdx_state,
                "detail": detail,
                "firstIssued": now,
                "lastUpdated": now,
            },
            "affects": affects,
            "properties": [
                {"name": "trivy:status", "value": meta["trivy_status"]},
            ],
        }
        if meta["source_url"]:
            entry["source"] = {"url": meta["source_url"]}
        if meta["description"]:
            entry["description"] = meta["description"]
        if meta["severity"]:
            entry["ratings"] = [{"severity": meta["severity"].lower()}]
        vulnerabilities.append(entry)

    doc = {
        "bomFormat": "CycloneDX",
        "specVersion": "1.6",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "timestamp": now,
            "component": {
                "type": "container",
                "bom-ref": image_bom_ref,
                "name": f"gl-fips-{app}",
                "version": version,
                "purl": image_purl,
            },
            "licenses": [{"license": {"id": "CC-BY-4.0"}}],
        },
        "components": [
            {
                "type": "container",
                "bom-ref": image_bom_ref,
                "name": f"gl-fips-{app}",
                "version": version,
                "purl": image_purl,
                "externalReferences": [
                    {
                        "type": "distribution",
                        "url": f"https://github.com/{repo_owner}/container-{app}",
                    }
                ],
            }
        ],
        "vulnerabilities": vulnerabilities,
    }
    return doc


def main():
    args = parse_args()
    vulns = collect_vulns(args.trivy_reports)
    by_status = {}
    for v in vulns.values():
        by_status[v["trivy_status"]] = by_status.get(v["trivy_status"], 0) + 1
    summary = ", ".join(f"{count} {status}" for status, count in sorted(by_status.items()))
    print(f"Collected {len(vulns)} unique vulnerabilities from {len(args.trivy_reports)} report(s): {summary}.")
    doc = build_vex(args.app, args.version, args.repo_owner, args.digest, vulns)
    with open(args.output, "w") as f:
        json.dump(doc, f, indent=2)
        f.write("\n")
    print(f"VEX written to {args.output} ({len(doc['vulnerabilities'])} entries).")


if __name__ == "__main__":
    main()
