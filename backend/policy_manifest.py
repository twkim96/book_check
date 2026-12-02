"""One place for every version that changes a duplicate-cleanup decision.

A sweep batch or recall watermark records the policy set ID so a later run
can tell, by comparing one value, whether earlier results were made under the
same rules. The detection ID covers only what decides which pairs become
candidates; when it changes a full sweep is due again. The judgment ID adds
what decides how a candidate is classified and judged.
"""

import hashlib
import json

RELEASE_VERSION = "1.6.0"
# Candidate generation of the periodic sweep (stage 3) and incremental recall.
SWEEP_DETECTION_VERSION = "sweep-detect-1"
# AI verdict policy for file pairs; the major part ("sweep-1") is the reuse key.
SWEEP_JUDGMENT_VERSION = "sweep-1.0"


def _components():
    # Imported lazily: these modules are heavy and some import each other.
    import content_map
    import copy_selection
    import duplicate_auditor
    import normalizer
    import quarantine_review

    detection = {
        "content_map": content_map.CONTENT_MAP_VERSION,
        "fingerprint": duplicate_auditor.FINGERPRINT_VERSION,
        "fingerprint_policy": duplicate_auditor.FINGERPRINT_POLICY_VERSION,
        "normalizer": normalizer.NORMALIZER_VERSION,
        "sweep_detection": SWEEP_DETECTION_VERSION,
    }
    # Keep judgment-only revisions out of the detection ID so existing maps
    # and detection watermarks can still be used.
    judgment = {
        "auditor": duplicate_auditor.AUDITOR_VERSION,
        "copy_selection": copy_selection.COPY_SELECTION_VERSION,
        "pair_policy": duplicate_auditor.PAIR_POLICY_VERSION,
        "quarantine_cleanup": quarantine_review.POLICY_VERSION,
        "sweep_judgment": SWEEP_JUDGMENT_VERSION,
    }
    return detection, judgment


def _digest(value) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(encoded.encode("ascii")).hexdigest()[:16]


def policy_manifest() -> dict:
    """Return the release, every component version, and the two set IDs."""
    detection, judgment = _components()
    return {
        "release": RELEASE_VERSION,
        "detection": detection,
        "judgment": judgment,
        "detection_policy_id": f"detect-{_digest(detection)}",
        "policy_set_id": f"policy-{_digest({'detection': detection, 'judgment': judgment})}",
    }


def detection_policy_id() -> str:
    return policy_manifest()["detection_policy_id"]


def policy_set_id() -> str:
    return policy_manifest()["policy_set_id"]


def judgment_major(version: str) -> str:
    """``sweep-1.0`` -> ``sweep-1``: the verdict reuse key ignores minor bumps."""
    head, _, rest = str(version).rpartition("-")
    major = rest.split(".", 1)[0]
    return f"{head}-{major}" if head else major


if __name__ == "__main__":
    print(json.dumps(policy_manifest(), indent=2, sort_keys=True))
