#!/usr/bin/env python3
"""
Generate a CycloneDX 1.6 standalone VEX blueprint from one or more Grype JSON reports.

All vulnerabilities found by Grype (CVE-*, GHSA-*, GO-*, etc.) are emitted with
analysis.state = "in_triage". No assertions are made. The intent is to produce a
skeleton that an external system (e.g. glvd2) can later enrich with real triage decisions.

The document declares the container image as a CycloneDX component so that
affects[].ref can point to it via a stable bom-ref (the container purl),
without depending on any SBOM serial number.
"""

import argparse
import json
import uuid
from datetime import datetime, timezone


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--grype-report", action="append", required=True,
                   metavar="FILE", dest="grype_reports",
                   help="Grype JSON report (--output json). Repeat for multiple arches.")
    p.add_argument("--app", required=True, help="Short app name, e.g. prometheus")
    p.add_argument("--version", required=True, help="Image version, e.g. 3.16.0")
    p.add_argument("--repo-owner", required=True,
                   help="GitHub repository owner, e.g. gardenlinux")
    p.add_argument("--digest", required=True,
                   help="Manifest index digest, e.g. sha256:abc123")
    p.add_argument("--output", required=True, help="Output VEX file path")
    return p.parse_args()


def collect_vulns(grype_reports):
    """Return a dict of vuln-ID -> {description, severity, source_url} from all reports.

    Accepts all IDs grype emits: CVE-*, GHSA-*, GO-*, etc.
    """
    vulns = {}
    for path in grype_reports:
        with open(path) as f:
            report = json.load(f)
        for match in report.get("matches", []):
            vuln = match.get("vulnerability", {})
            vuln_id = vuln.get("id", "")
            if not vuln_id:
                continue
            if vuln_id in vulns:
                continue
            vulns[vuln_id] = {
                "description": vuln.get("description", ""),
                "severity": vuln.get("severity", ""),
                "source_url": vuln.get("dataSource", ""),
            }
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
        entry = {
            "bom-ref": vuln_id,
            "id": vuln_id,
            "analysis": {
                "state": "in_triage",
                "detail": "Under investigation. No assertion has been made yet.",
                "firstIssued": now,
                "lastUpdated": now,
            },
            "affects": [{"ref": image_bom_ref}],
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
    vulns = collect_vulns(args.grype_reports)
    print(f"Collected {len(vulns)} unique vulnerabilities from {len(args.grype_reports)} report(s).")
    doc = build_vex(args.app, args.version, args.repo_owner, args.digest, vulns)
    with open(args.output, "w") as f:
        json.dump(doc, f, indent=2)
        f.write("\n")
    print(f"VEX written to {args.output} ({len(doc['vulnerabilities'])} entries).")


if __name__ == "__main__":
    main()
