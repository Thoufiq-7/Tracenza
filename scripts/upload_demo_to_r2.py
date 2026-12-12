"""Upload local demo sample files to Cloudflare R2 matching demo_data/manifest.json.

Usage (with R2_* environment variables set):
    cd backend
    python ../scripts/upload_demo_to_r2.py
"""

import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
BACKEND = os.path.join(ROOT, "backend")
sys.path.insert(0, BACKEND)

from app.core.storage import storage  # noqa: E402

LOCAL_SOURCE_MAP = {
    "demo/documents/lease_valid.pdf": "sample_docs/demo/apex/land_title_deed.pdf",
    "demo/documents/fire_noc_valid.pdf": "sample_docs/demo/apex/fire_noc_2024.pdf",
    "demo/documents/fire_noc_expired.pdf": "sample_docs/demo/zenith/fire_noc_renewed.pdf",
    "demo/documents/university_noc_valid.pdf": "sample_docs/demo/apex/aktu_noc_2026.pdf",
    "demo/documents/university_noc_expired.pdf": "sample_docs/demo/zenith/university_noc.pdf",
    "demo/documents/building_plan_valid.pdf": "sample_docs/demo/apex/sanctioned_building_plan.pdf",
    "demo/documents/building_plan_incomplete.pdf": "sample_docs/demo/zenith/building_plan.pdf",
    "demo/documents/faculty_valid.pdf": "sample_docs/demo/apex/faculty_list_2026_27.pdf",
    "demo/documents/faculty_incomplete.pdf": "sample_docs/demo/zenith/faculty_list.pdf",
    "demo/documents/undertaking_valid.pdf": "sample_docs/demo/apex/affidavit_estamp.pdf",
    "demo/documents/campus_boundary_valid.geojson": "sample_docs/demo/apex/campus_boundary.geojson",
    "demo/images/lab_photo_sample.jpg": "sample_docs/demo/apex/apex_lab_placeholder.jpg",
    "demo/documents/synthetic_lease_agreement.pdf": "sample_docs/demo/synthetic/institutional_lease_agreement.pdf",
    "demo/documents/synthetic_fire_safety_certificate.pdf": "sample_docs/demo/synthetic/fire_safety_inspection_certificate.pdf",
    "demo/documents/synthetic_university_affiliation_noc.pdf": "sample_docs/demo/synthetic/university_affiliation_noc.pdf",
    "demo/documents/synthetic_building_approval_report.pdf": "sample_docs/demo/synthetic/building_approval_occupancy_report.pdf",
    "demo/documents/synthetic_faculty_register.pdf": "sample_docs/demo/synthetic/faculty_information_staff_register.pdf",
    "demo/documents/synthetic_institutional_undertaking.pdf": "sample_docs/demo/synthetic/institutional_undertaking.pdf",
    "demo/documents/synthetic_infrastructure_report.pdf": "sample_docs/demo/synthetic/infrastructure_details_report.pdf",
    "demo/documents/synthetic_land_ownership_report.pdf": "sample_docs/demo/synthetic/land_ownership_property_report.pdf",
    "demo/documents/synthetic_cross_document_report.pdf": "sample_docs/demo/synthetic/cross_document_consistency_report.pdf",
}


def main() -> None:
    if not storage.has_r2:
        raise SystemExit("ERROR: Cloudflare R2 credentials/bucket are not configured in environment.")
    conn = storage.check_r2_connection()
    print(f"Connected to Cloudflare R2 bucket '{conn['bucket']}' at {conn['endpoint']}")

    manifest_path = os.path.join(ROOT, "demo_data", "manifest.json")
    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    uploaded = 0
    for item in manifest.get("documents", []):
        key = item["object_key"]
        rel_src = LOCAL_SOURCE_MAP.get(key)
        if not rel_src:
            print(f"SKIP {item['id']}: no local mapping for {key}")
            continue
        full_src = os.path.join(ROOT, rel_src)
        if not os.path.exists(full_src):
            print(f"MISSING {item['id']}: {full_src}")
            continue
        with open(full_src, "rb") as df:
            data = df.read()
        storage.upload_bytes(data, key, content_type=item.get("file_type", "application/octet-stream"))
        print(f"UPLOADED {item['id']} -> r2://{conn['bucket']}/{key} ({len(data)} bytes)")
        uploaded += 1
    print(f"Done: {uploaded} demo documents uploaded to Cloudflare R2.")


if __name__ == "__main__":
    main()
