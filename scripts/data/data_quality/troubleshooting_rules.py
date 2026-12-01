"""Quality checks for reviewed makeup advice records; no approval or DB writes."""

from __future__ import annotations

import re
from collections import defaultdict

from quality_gate import require

P = "makeup_troubleshooting_"
RELEASE = P + "release"
PROBLEM = P + "problem"
SITUATION = P + "situation"
SOURCE = P + "source"
PEVIDENCE = P + "problem_evidence"
SEVIDENCE = P + "situation_evidence"
PRIMARY_KEYS = {
    RELEASE: ("dataset_version",),
    PROBLEM: ("dataset_version", "problem_id"),
    SITUATION: ("dataset_version", "situation_id"),
    SOURCE: ("dataset_version", "source_id"),
    PEVIDENCE: ("dataset_version", "problem_id", "evidence_position"),
    SEVIDENCE: ("dataset_version", "situation_id", "reference_position"),
}
PROJECTION = {
    RELEASE: (
        "dataset_version",
        "provenance",
        "dataset_sha256",
        "publish_status",
        "reviewed_by",
        "reviewed_at",
    ),
    PROBLEM: (
        "dataset_version",
        "problem_id",
        "category_number",
        "category",
        "question",
        "clarifying_conditions",
        "selection_evidence_status",
    ),
    SITUATION: (
        "dataset_version",
        "situation_id",
        "problem_id",
        "selection_condition",
        "solution_draft",
        "original_evidence_cell",
        "solution_evidence_scope",
        "safety_class",
        "service_status",
        "reviewed_by",
        "reviewed_at",
        "approval_basis",
    ),
    SOURCE: (
        "dataset_version",
        "source_id",
        "source_role",
        "title",
        "links",
        "metadata",
        "checked_at",
        "usage_status",
        "reviewed_by",
        "reviewed_at",
    ),
    PEVIDENCE: (
        "dataset_version",
        "problem_id",
        "evidence_position",
        "source_id",
        "source_role",
        "relation",
        "scope",
        "survey_products_nonzero",
        "survey_products_with_data",
        "metadata",
    ),
    SEVIDENCE: (
        "dataset_version",
        "situation_id",
        "reference_position",
        "source_id",
        "source_role",
        "source_note",
        "evidence_summary",
        "applies_to",
        "limitation",
    ),
}
POSITIONS = {"evidence_position", "reference_position"}
PROBLEM_ID = re.compile(r"[A-Z]+-[0-9]+")
SITUATION_ID = re.compile(r"[A-Z]+-[0-9]+-S[0-9]+")
SHA256 = re.compile(r"[0-9a-f]{64}")
PUBLISHED = ("draft", "approved", "retired")
OCCURRENCE = (
    "direct_occurrence",
    "reported_occurrence",
    "broader_occurrence",
    "safety_rationale",
    "reviewer_accepted",
)
SCOPES = ("직접", "안전", "응용", "조건부", "추가 검수", "원인 미확인")
GENERAL_SCOPES = {"직접", "응용", "조건부"}


def text(v):
    return isinstance(v, str) and bool(v.strip())


def positive(v):
    return type(v) is int and 0 < v <= 2147483647


def identity(table, row):
    key = []
    for col in PRIMARY_KEYS[table]:
        value = row[col]
        require(
            positive(value) if col in POSITIONS else text(value),
            f"Invalid troubleshooting key: {table}.{col}",
        )
        key.append(value)
    return tuple(key)


def audit_troubleshooting(tables):
    """Check projected tables and predict general-serving keys, not advice quality."""
    require(
        isinstance(tables, dict) and set(tables) == set(PROJECTION),
        "Missing or unexpected troubleshooting tables",
    )
    index = {}
    findings = []
    serving = []

    def issue(severity, code, table, row, message):
        findings.append(
            {
                "severity": severity,
                "code": code,
                "table": table,
                "key": list(identity(table, row)),
                "message": message,
            }
        )

    def error(ok, code, table, row, message):
        if not ok:
            issue("ERROR", code, table, row, message)

    def review(ok, code, table, row, message):
        if not ok:
            issue("REVIEW", code, table, row, message)

    for table, cols in PROJECTION.items():
        require(isinstance(tables[table], list), f"Invalid projected rows: {table}")
        entries = {}
        for row in tables[table]:
            require(
                isinstance(row, dict) and set(row) == set(cols),
                f"Unexpected projected columns: {table}",
            )
            key = identity(table, row)
            require(key not in entries, f"Duplicate primary key: {table}")
            entries[key] = row
            for name, value in row.items():
                if name not in {"provenance", "links", "metadata"}:
                    require(
                        not isinstance(value, (list, dict)),
                        f"Expected scalar field: {table}.{name}",
                    )
        index[table] = entries

    def related(table, *key):
        return index[table].get(tuple(key))

    active = [r for r in tables[RELEASE] if r["publish_status"] == "approved"]
    for r in tables[RELEASE]:
        error(
            isinstance(r["provenance"], dict),
            "release_provenance",
            RELEASE,
            r,
            "Release provenance must be an object",
        )
        error(
            isinstance(r["dataset_sha256"], str) and bool(SHA256.fullmatch(r["dataset_sha256"])),
            "dataset_sha256",
            RELEASE,
            r,
            "Dataset checksum format invalid",
        )
        error(r["publish_status"] in PUBLISHED, "publish_status", RELEASE, r, "Invalid status")
        if r["publish_status"] == "approved":
            error(
                len(active) == 1,
                "multiple_active_release",
                RELEASE,
                r,
                "Only one approved release may be active",
            )
            error(
                text(r["reviewed_by"]) and text(r["reviewed_at"]),
                "release_review",
                RELEASE,
                r,
                "Approved release requires reviewer and reviewed time",
            )

    for r in tables[PROBLEM]:
        error(
            related(RELEASE, r["dataset_version"]) is not None,
            "problem_release_fk",
            PROBLEM,
            r,
            "Missing release",
        )
        error(
            bool(PROBLEM_ID.fullmatch(r["problem_id"])),
            "problem_id",
            PROBLEM,
            r,
            "Invalid problem ID",
        )
        error(
            type(r["category_number"]) is int and 1 <= r["category_number"] <= 16,
            "problem_category",
            PROBLEM,
            r,
            "Category number outside 1..16",
        )
        error(
            all(text(r[k]) for k in ("category", "question", "clarifying_conditions")),
            "problem_required",
            PROBLEM,
            r,
            "Required problem text absent",
        )
        error(
            r["selection_evidence_status"] in OCCURRENCE + ("needs_more_evidence",),
            "problem_evidence_status",
            PROBLEM,
            r,
            "Invalid problem evidence status",
        )

    for r in tables[SOURCE]:
        error(
            related(RELEASE, r["dataset_version"]) is not None,
            "source_release_fk",
            SOURCE,
            r,
            "Missing release",
        )
        error(
            r["source_role"] in ("problem_selection", "solution"),
            "source_role",
            SOURCE,
            r,
            "Invalid source role",
        )
        error(
            text(r["title"]) and isinstance(r["links"], list) and isinstance(r["metadata"], dict),
            "source_shape",
            SOURCE,
            r,
            "Invalid source title/links/metadata",
        )
        error(
            r["usage_status"] in ("pending", "approved", "blocked", "withdrawn"),
            "source_status",
            SOURCE,
            r,
            "Invalid source usage status",
        )
        if r["usage_status"] == "approved":
            error(
                all(text(r[k]) for k in ("checked_at", "reviewed_by", "reviewed_at")),
                "source_review",
                SOURCE,
                r,
                "Approved source lacks review metadata",
            )

    for r in tables[PEVIDENCE]:
        version = r["dataset_version"]
        ref = related(SOURCE, version, r["source_id"])
        error(
            related(PROBLEM, version, r["problem_id"]) is not None,
            "problem_evidence_fk",
            PEVIDENCE,
            r,
            "Evidence references missing problem",
        )
        error(
            ref is not None
            and ref["source_role"] == "problem_selection"
            and r["source_role"] == "problem_selection",
            "problem_source_role",
            PEVIDENCE,
            r,
            "Evidence source missing or role differs",
        )
        error(
            r["relation"] in OCCURRENCE and text(r["scope"]) and isinstance(r["metadata"], dict),
            "problem_evidence_shape",
            PEVIDENCE,
            r,
            "Invalid relation/scope/metadata",
        )
        n, total = r["survey_products_nonzero"], r["survey_products_with_data"]
        error(
            positive(n) and positive(total) and total >= n
            if r["source_id"] == "OY_SURVEY"
            else n is None and total is None,
            "survey_counts",
            PEVIDENCE,
            r,
            "Invalid selection survey counts",
        )

    evidence = defaultdict(list)
    for r in tables[SEVIDENCE]:
        version = r["dataset_version"]
        ref = related(SOURCE, version, r["source_id"])
        error(
            related(SITUATION, version, r["situation_id"]) is not None,
            "situation_evidence_fk",
            SEVIDENCE,
            r,
            "Evidence references missing situation",
        )
        error(
            ref is not None and ref["source_role"] == "solution" and r["source_role"] == "solution",
            "solution_source_role",
            SEVIDENCE,
            r,
            "Evidence source missing or role differs",
        )
        fields = ("evidence_summary", "applies_to", "limitation")
        error(
            text(r["source_note"]) and all(r[k] is None or text(r[k]) for k in fields),
            "solution_evidence_shape",
            SEVIDENCE,
            r,
            "Invalid evidence text",
        )
        eligible = (
            ref is not None
            and ref["source_role"] == r["source_role"] == "solution"
            and ref["usage_status"] == "approved"
            and all(text(r[k]) for k in fields)
        )
        evidence[(version, r["situation_id"])].append(eligible)

    for r in tables[SITUATION]:
        version = r["dataset_version"]
        problem = related(PROBLEM, version, r["problem_id"])
        release = related(RELEASE, version)
        error(problem is not None, "situation_problem_fk", SITUATION, r, "Missing parent problem")
        error(
            bool(SITUATION_ID.fullmatch(r["situation_id"]))
            and isinstance(r["problem_id"], str)
            and r["situation_id"].startswith(r["problem_id"] + "-"),
            "situation_id",
            SITUATION,
            r,
            "Situation ID does not belong to problem",
        )
        error(
            all(
                text(r[k])
                for k in ("selection_condition", "solution_draft", "original_evidence_cell")
            ),
            "situation_required",
            SITUATION,
            r,
            "Required condition/solution/evidence absent",
        )
        error(
            r["solution_evidence_scope"] in SCOPES,
            "solution_scope",
            SITUATION,
            r,
            "Invalid solution evidence scope",
        )
        error(
            r["safety_class"] in ("unreviewed", "general", "safety_review_required")
            and r["service_status"] in PUBLISHED,
            "situation_status",
            SITUATION,
            r,
            "Invalid safety or service state",
        )
        if r["service_status"] == "approved":
            error(
                r["safety_class"] != "unreviewed"
                and all(text(r[k]) for k in ("reviewed_by", "reviewed_at", "approval_basis")),
                "solution_review",
                SITUATION,
                r,
                "Approved solution lacks review metadata",
            )
        refs = evidence[(version, r["situation_id"])]
        eligible = (
            release is not None
            and release["publish_status"] == "approved"
            and r["service_status"] == "approved"
            and r["safety_class"] == "general"
            and problem is not None
            and problem["selection_evidence_status"] != "needs_more_evidence"
            and r["solution_evidence_scope"] in GENERAL_SCOPES
            and refs
            and all(refs)
        )
        if eligible:
            serving.append([version, r["situation_id"]])
        elif (
            release is not None
            and release["publish_status"] == "approved"
            and r["service_status"] == "approved"
            and r["safety_class"] == "general"
        ):
            review(
                False,
                "general_serving_excluded",
                SITUATION,
                r,
                "Approved general solution is excluded by evidence/publication conditions",
            )
    return {"findings": findings, "serving_keys": sorted(serving)}
