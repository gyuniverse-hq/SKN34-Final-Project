"""Synthetic identities and SQL sessions, independent from operating product data."""

from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from app.repositories.ingredient_identity_repository import (
    CERAMIDE_FAMILY,
    HYALURONIC_FAMILY,
    IngredientIdentityRepository,
)
from app.repositories.ingredient_repository import catalog_fingerprint
from app.schemas.ingredient import IngredientEntry, IngredientIdentity, IngredientLookupResult
from app.services.ingredient_service import evaluate_ingredient
from tests.test_ingredient_api import Session, get, setup
from tests.test_ingredient_api import data as data
from tests.test_ingredient_service import condition
from tests.test_ingredient_service import evidence as evidence


@pytest.fixture
def anyio_backend():
    return "asyncio"


def identity(number, **changes):
    return IngredientIdentity(
        mfds_ingredient_id=number,
        name_ko=f"standard-{number}",
        source_hash="a" * 64,
        match_method="exact_name",
        rule_version="fixture-v1",
        **changes,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("query", ["세라마이드", "세라마이드 계열", "ceramides"])
async def test_ceramide_family_resolves_each_exact_standard_without_guessing(query):
    repo = IngredientIdentityRepository(None)
    members = [
        identity(i + 1).model_copy(update={"name_ko": name})
        for i, name in enumerate(CERAMIDE_FAMILY)
    ]
    repo.resolve = AsyncMock(side_effect=members)
    match = await repo.resolve_option_name(query)
    assert match.identity is None and match.status == "resolved"
    assert match.family_members == tuple(members)
    assert [call.args[0] for call in repo.resolve.call_args_list] == list(CERAMIDE_FAMILY)


@pytest.mark.anyio
async def test_partial_family_is_not_a_complete_family_or_a_single_ingredient():
    repo = IngredientIdentityRepository(None)
    repo.resolve = AsyncMock(side_effect=[identity(i + 1) for i in range(9)] + [None])
    assert (await repo.resolve_option_name("세라마이드")).status == "unresolved"
    repo.resolve = AsyncMock(return_value=identity(1))
    match = await repo.resolve_option_name("세라마이드엔피")
    assert match.identity == identity(1) and match.family_members == ()
    repo.resolve.assert_awaited_once_with("세라마이드엔피")


@pytest.mark.anyio
async def test_approved_hyaluronic_general_name_is_a_family_but_canonical_names_are_exact():
    repo = IngredientIdentityRepository(None)
    members = [
        identity(i + 1).model_copy(update={"name_ko": name})
        for i, name in enumerate(HYALURONIC_FAMILY)
    ]
    repo.resolve = AsyncMock(side_effect=members)
    match = await repo.resolve_option_name("히알루론산")
    assert match.family_members == tuple(members)
    assert match.family_name == "히알루론산 계열 (hyaluronic-family-v1)"
    for member in members:
        repo.resolve = AsyncMock(return_value=member)
        exact = await repo.resolve_option_name(member.name_ko)
        assert exact.identity == member and not exact.family_members
        repo.resolve.assert_awaited_once_with(member.name_ko)


def row(number, oy=101, **changes):
    values = dict(method="exact_name", rule="fixture-v1", reviewer=None, stamp=None)
    values.update(changes)
    return (
        number,
        f"standard-{number}",
        "a" * 64,
        oy,
        values["method"],
        values["rule"],
        values["reviewer"],
        values["stamp"],
        f"standard-{number}",
        f"english-{number}",
        f"alias-{number}",
    )


@pytest.mark.parametrize("operator,expected", [("includes", "MATCH"), ("excludes", "NOT_MATCH")])
def test_alias_presence_uses_identity_and_preserves_raw_name(evidence, operator, expected):
    evidence.ingredients[1].identity = identity(82)
    result = evaluate_ingredient(
        condition("unrelated official spelling", operator),
        IngredientLookupResult(status="ok", evidence=evidence),
        identity(82),
    )
    assert result.verdict == expected
    assert evidence.ingredients[1].name == "Panthenol"
    assert result.query_identity.mfds_ingredient_id == 82


@pytest.mark.parametrize("operator,expected", [("includes", "NOT_MATCH"), ("excludes", "MATCH")])
@pytest.mark.parametrize(
    "coverage,normalization", [("full", "verified"), ("partial", "unverified")]
)
def test_absence_requires_every_entry_identity(
    evidence, operator, expected, coverage, normalization
):
    evidence.ingredient_coverage = coverage
    evidence.normalization_status = normalization
    for index, item in enumerate(evidence.ingredients):
        item.identity = identity(index + 1)
    lookup = IngredientLookupResult(status="ok", evidence=evidence)
    before = evidence.model_dump(mode="json")
    result = evaluate_ingredient(condition("different", operator), lookup, identity(82))
    assert result.reason == (
        "ingredient_absent" if coverage == "full" else "ingredient_absent_registered_list"
    )
    assert evidence.model_dump(mode="json") == before
    assert (
        evaluate_ingredient(condition("different", operator), lookup, identity(82)).verdict
        == expected
    )
    evidence.ingredients[0].identity = None
    assert (
        evaluate_ingredient(condition("different", operator), lookup, identity(82)).verdict
        == "UNKNOWN"
    )


@pytest.mark.parametrize(
    "coverage,normalization", [("full", "verified"), ("partial", "unverified")]
)
def test_same_id_different_snapshot_cannot_be_absence(evidence, coverage, normalization):
    evidence.ingredient_coverage = coverage
    evidence.normalization_status = normalization
    evidence.ingredients = [IngredientEntry(name="other", sequence=1, identity=identity(82))]
    query = identity(82).model_copy(update={"source_hash": "b" * 64})
    result = evaluate_ingredient(
        condition("different", "excludes"),
        IngredientLookupResult(status="ok", evidence=evidence),
        query,
    )
    assert (result.verdict, result.reason) == ("UNKNOWN", "ingredient_identity_version_mismatch")


@pytest.mark.parametrize("fault", ["missing_query", "bad_order", "duplicate_name", "wrong_option"])
def test_registered_list_policy_keeps_identity_integrity_and_selection_guards(evidence, fault):
    evidence.ingredient_coverage = "partial"
    evidence.normalization_status = "unverified"
    for index, item in enumerate(evidence.ingredients):
        item.identity = identity(index + 1)
    request, query = condition("different", "excludes"), identity(82)
    if fault == "missing_query":
        query = None
    elif fault == "bad_order":
        evidence.ingredients[1].sequence = 1
    elif fault == "duplicate_name":
        evidence.ingredients[1].name = evidence.ingredients[0].name
    elif fault == "wrong_option":
        request.option_id = "foreign"
    before = evidence.model_dump(mode="json")
    result = evaluate_ingredient(
        request, IngredientLookupResult(status="ok", evidence=evidence), query
    )
    assert result.verdict == "UNKNOWN"
    assert evidence.model_dump(mode="json") == before


@pytest.mark.anyio
async def test_current_identity_select_is_read_only_and_ignores_invalid_provenance():
    session = Session(
        [
            [row(82), row(83, oy=102, method="manual")],
            [(82, "standard-82", "english-82", "alias-82")],
        ]
    )
    found = await IngredientIdentityRepository(session).for_entries([101, 102])
    assert set(found) == {101}
    assert "is_current IS true" in str(session.statements[0])
    assert "oy_mfds_ingredient_map" in str(session.statements[0])


@pytest.mark.anyio
@pytest.mark.parametrize(
    "rows", [[], [row(82) + (False, False, False), row(83) + (False, False, False)]]
)
async def test_query_missing_or_ambiguous_identity_stays_unresolved(rows):
    assert await IngredientIdentityRepository(Session([rows])).resolve("unknown") is None


@pytest.mark.anyio
async def test_official_query_can_resolve_without_oliveyoung_mapping():
    session = Session([[row(82, oy=None, method=None, rule=None) + (False, True, True)]])
    found = await IngredientIdentityRepository(session).resolve("Official English Name")
    assert found.mfds_ingredient_id == 82 and found.match_method == "english_name"


def test_manual_identity_cannot_be_asserted_without_review():
    with pytest.raises(ValidationError):
        IngredientIdentity(
            mfdsIngredientId=82, nameKo="standard", sourceHash="a" * 64, matchMethod="manual"
        )


def test_colorless_product_uses_reviewed_option_without_inventing_shade(client, data):
    product, _, raw, entries, mapping = data
    mapping.shade_id = None
    mapping.catalog_fingerprint = catalog_fingerprint(*product, [])
    setup(client, (product, [], raw, entries, mapping))
    body = client.get(
        "/api/products/oy-fixture/ingredients", params={"ingredientName": "Panthenol"}
    ).json()
    assert body["shadeId"] is None and body["optionId"] == mapping.option_id
    assert body["verdict"] == "MATCH"


def test_api_to_canonical_ids_including_query_and_original_text(client, data):
    product, shades, raw, entries, _ = data
    session = setup(
        client,
        data,
        [
            [product],
            shades,
            [raw],
            entries,
            [row(1, oy=1), row(2, oy=2)],
            [(1, "standard-1", "english-1", "alias-1"), (2, "standard-2", "english-2", "alias-2")],
            [row(2, oy=2) + (False, True, True)],
        ],
    )
    body = get(client, ingredientName="official alias").json()
    assert body["verdict"] == "MATCH"
    assert body["ingredients"][1]["name"] == "Panthenol"
    assert body["ingredients"][1]["identity"]["mfdsIngredientId"] == 2
    assert body["conditions"][0]["queryIdentity"]["mfdsIngredientId"] == 2
    assert len(session.statements) == 7


@pytest.mark.anyio
@pytest.mark.parametrize(
    "method,raw_name",
    [
        ("official_synonym", "removed alias"),
        ("amount_suffix_exact", "different(10ppm)"),
        ("manual", "standard-82"),
    ],
)
async def test_stale_links_and_unversioned_manual_reviews_do_not_gain_current_hash(
    method, raw_name
):
    old = list(row(82, method=method, reviewer="Reviewer", stamp="2026-01-01T00:00:00Z"))
    old[8] = raw_name
    assert await IngredientIdentityRepository(Session([[tuple(old)]])).for_entries([101]) == {}


@pytest.mark.anyio
async def test_new_competing_synonym_invalidates_previously_unique_link():
    current = list(row(82, method="official_synonym"))
    current[8] = "alias-82"
    session = Session(
        [
            [tuple(current)],
            [
                (82, "standard-82", "english-82", "alias-82"),
                (83, "standard-83", "english-83", "alias-82"),
            ],
        ]
    )
    assert await IngredientIdentityRepository(session).for_entries([101]) == {}


@pytest.mark.anyio
@pytest.mark.parametrize("competing", [True, False])
async def test_amount_alias_query_rechecks_current_base_identity_before_absence(
    competing, evidence
):
    mapped = list(row(82, method="amount_suffix_synonym"))
    mapped[8] = "alias-82(10ppm)"
    standards = [(82, "standard-82", "english-82", "alias-82")]
    if competing:
        standards.append((83, "standard-83", "english-83", "alias-82"))
    session = Session([[tuple(mapped) + (False, False, False)], [tuple(mapped)], standards])
    query = await IngredientIdentityRepository(session).resolve("alias-82(10ppm)")
    evidence.ingredients = [IngredientEntry(name="standard-83", sequence=1, identity=identity(83))]
    check = evaluate_ingredient(
        condition("alias-82(10ppm)", "excludes"),
        IngredientLookupResult(status="ok", evidence=evidence),
        query,
    )
    assert check.verdict == ("UNKNOWN" if competing else "MATCH")


@pytest.mark.anyio
async def test_api_resolve_rejects_unreviewed_split_alias(monkeypatch):
    from app.repositories import ingredient_identity_repository as repository

    monkeypatch.setattr(repository, "_approvals", lambda: frozenset())
    original = list(row(82, oy=None, method=None, rule=None))
    original[10] = "코코아버터,카카오씨드버터"
    session = Session([[tuple(original) + (False, False, True)]])
    assert await IngredientIdentityRepository(session).resolve("코코아버터") is None


@pytest.mark.anyio
async def test_api_resolve_accepts_approved_split_alias(monkeypatch):
    from app.repositories import ingredient_identity_repository as repository

    monkeypatch.setattr(
        repository,
        "_approvals",
        lambda: frozenset({(82, "코코아버터", "a" * 64)}),
    )
    original = list(row(82, oy=None, method=None, rule=None))
    original[10] = "코코아버터,카카오씨드버터"
    session = Session([[tuple(original) + (False, False, True)]])
    found = await IngredientIdentityRepository(session).resolve("코코아버터")
    assert found is not None and found.mfds_ingredient_id == 82
    assert found.match_method == "official_synonym"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "query,flags,method",
    [
        ("standard-82", (True, False, True), "standard_name"),
        ("english-82", (False, True, True), "english_name"),
    ],
)
async def test_official_query_keeps_priority_over_another_ids_synonym(query, flags, method):
    standard = row(82, oy=None)
    alias = (*row(83, oy=None)[:10], f"{query}^other")
    session = Session([[alias + (False, False, True), standard + flags]])
    found = await IngredientIdentityRepository(session).resolve(query)
    assert found is not None and (found.mfds_ingredient_id, found.match_method) == (82, method)


@pytest.mark.anyio
async def test_approved_alias_cannot_hide_competing_unapproved_id(monkeypatch):
    from app.repositories import ingredient_identity_repository as repository

    monkeypatch.setattr(repository, "_approvals", lambda: frozenset({(82, "shared", "a" * 64)}))
    rows = [(*row(i, oy=None)[:10], f"shared^alias-{i}", False, False, True) for i in (82, 83)]
    assert await IngredientIdentityRepository(Session([rows])).resolve("shared") is None


@pytest.mark.anyio
@pytest.mark.parametrize("competing", [False, True])
async def test_english_amount_product_link_requires_unique_dictionary_owner(competing):
    mapped = list(row(82, method="amount_suffix_exact"))
    mapped[8] = "English-82(10ppm)"
    standards = [(82, "standard-82", "english-82", "alias-82")]
    if competing:
        standards.append((83, "standard-83", "english-83", "english-82"))
    repo = IngredientIdentityRepository(Session([[tuple(mapped)], standards]))
    assert set(await repo.for_entries([101])) == (set() if competing else {101})


@pytest.mark.anyio
@pytest.mark.parametrize(
    "name,official_id,other_id",
    [
        ("마카다미아씨오일", 18275, 90),
        ("캐모마일꽃오일", 2957, 18237),
    ],
)
async def test_unreviewed_official_alias_collision_stays_unresolved(name, official_id, other_id):
    official = list(row(official_id, method="exact_name"))
    official[1] = name
    official[8] = name
    other = list(row(other_id, method="official_synonym"))
    other[8] = name
    other[10] = name
    standards = [
        (official_id, name, "official-english", ""),
        (other_id, "other-standard", "other-english", name),
    ]

    # An explicit dictionary query can name the official owner.
    query = IngredientIdentityRepository(
        Session([[tuple(official) + (True, False, True), tuple(other) + (False, False, True)]])
    )
    assert (await query.resolve(name)).mfds_ingredient_id == official_id

    # A product label may also denote the competing raw material.
    entry = IngredientIdentityRepository(Session([[tuple(official)], standards]))
    assert await entry.for_entries([101]) == {}

    # A link to the competing ID cannot become a confirmed synonym either.
    other_entry = IngredientIdentityRepository(Session([[tuple(other)], standards]))
    assert await other_entry.for_entries([101]) == {}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "name,standard,expected_id",
    [
        ("미네랄 오일", "미네랄오일", 317),
        ("판 테 놀", "판테놀", 123),
    ],
)
async def test_unique_hangul_spacing_resolves_through_official_owner(name, standard, expected_id):
    hit = row(expected_id)
    hit = (hit[0], standard, *hit[2:])
    repo = IngredientIdentityRepository(Session([[], [hit], [hit + (True, False, True)]]))
    result = await repo.resolve_option_name(name)
    assert result.status == "resolved" and result.identity.mfds_ingredient_id == expected_id


@pytest.mark.anyio
async def test_compact_spelling_preserves_competing_owners():
    first, second = row(317), row(318)
    repo = IngredientIdentityRepository(Session([[], [first, second]]))
    result = await repo.resolve_option_name("미네랄 오일")
    assert result.identity is None and result.status == "ambiguous"
    assert result.suggestions == ("standard-317", "standard-318")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "digest,expected",
    [(None, "unverified_alias"), ("b" * 64, "unverified_alias"), ("a" * 64, "resolved")],
)
async def test_split_english_field_needs_current_source_approval(monkeypatch, digest, expected):
    import app.core.ingredient_alias_approval as policy

    monkeypatch.setattr(
        policy, "get_ingredient_alias_approvals", lambda: {(317, "mineral oil", digest)}
    )
    hit = row(317)
    hit = (*hit[:9], "Mineral Oil,Paraffinum Liquidum", *hit[10:])
    repo = IngredientIdentityRepository(Session([[], [hit]]))
    result = await repo.resolve_option_name("Mineral Oil")
    assert result.status == expected
    assert (result.identity.mfds_ingredient_id if result.identity else None) == (
        317 if expected == "resolved" else None
    )
