import json

import pytest

from app.core.errors import ApiError, UpstreamError
from app.schemas.catalog import CatalogLook, CatalogLookTag
from app.schemas.chat import ChatRequest
from app.services.chat_service import ChatService, get_chat_service
from tests.test_style_recipe import StyleCatalog, video


class Looks(StyleCatalog):
    async def fetch_style_looks(self):
        return [video().model_copy(update={"title": "출근 SYNTHETIC style"})]

    async def fetch_looks(self):
        return [CatalogLook(id="daily", title="출근 Daily look", tags=["daily"], items=[])]


class ReviewedTopicLooks(StyleCatalog):
    async def fetch_look_tags(self, ids):
        return [
            CatalogLookTag(
                video_id=f"VIDEO-{item}",
                youtube_id=item,
                review_status="user_reviewed",
                rubric_version="look-comparison-v3",
                attributes={"primary_emphasis": ["eyes" if item.startswith("eye") else "lips"]},
            )
            for item in ids
        ]


def topic_look(look_id, title):
    return video().model_copy(
        update={
            "id": look_id,
            "title": title,
            "video_url": f"https://www.youtube.com/watch?v={look_id}",
        }
    )


TOPIC_CHANGES = [
    {"slot": "eyes", "action": "set", "evidence": "눈화장", "value": "눈화장"},
    {"slot": "lips", "action": "set", "evidence": "립이", "value": "립이"},
]


class Model:
    configured = True

    def __init__(
        self, indexes, match="출근", adjustments=None, changes=None, intro=None, mood_matches=None
    ):
        self.indexes = indexes
        self.match = match
        self.adjustments = adjustments or []
        self.changes = changes or []
        self.intro = intro
        self.mood_matches = mood_matches
        self.messages = None
        self.intro_messages = None

    async def complete_with_tools(self, messages, tools, *, required_tool=None):
        if not tools:
            self.intro_messages = messages
            return ({"choices": [{"message": {"content": self.intro}}]}, 1.0)
        self.messages = messages
        assert required_tool == "select_looks"
        return (
            {
                "choices": [
                    {
                        "finish_reason": "tool_calls",
                        "message": {
                            "tool_calls": [
                                {
                                    "type": "function",
                                    "function": {
                                        "name": "select_looks",
                                        "arguments": json.dumps(
                                            {
                                                "looks": self.mood_matches
                                                if self.mood_matches is not None
                                                else [
                                                    {"index": i, "match": self.match}
                                                    for i in self.indexes
                                                ],
                                                "adjustments": self.adjustments,
                                                "changes": self.changes,
                                            }
                                        ),
                                    },
                                }
                            ]
                        },
                    }
                ]
            },
            1.0,
        )


@pytest.mark.anyio
async def test_empty_look_catalog_offers_general_advice_without_inventing_a_look():
    class EmptyLooks(StyleCatalog):
        async def fetch_style_looks(self):
            return []

        async def fetch_looks(self):
            return []

    model = Model([])
    response = await ChatService(None, model, EmptyLooks()).answer(
        ChatRequest(message="결혼식 하객룩 메이크업 추천해줘", locale="ko", style_search=True)
    )
    assert response.style_candidates == []
    assert "일반적인 메이크업 방법" in response.answer
    assert model.messages is None


@pytest.mark.anyio
async def test_empty_catalog_gives_general_advice_when_model_can_answer():
    class EmptyLooks(StyleCatalog):
        async def fetch_style_looks(self):
            return []

        async def fetch_looks(self):
            return []

    model = Model([], intro="눈과 입술 중 한쪽을 은은하게 강조해 보세요.")
    response = await ChatService(None, model, EmptyLooks()).answer(
        ChatRequest(message="결혼식 하객룩 메이크업 추천해줘", locale="ko", style_search=True)
    )
    assert response.style_candidates == []
    assert "은은하게 강조해 보세요" in response.answer
    assert "제목과 태그" in response.answer
    assert model.messages is None


@pytest.mark.anyio
async def test_unmatched_look_count_request_still_gives_general_advice():
    model = Model([], intro="눈과 입술의 색을 차분하게 조절해 보세요.")
    response = await ChatService(None, model, Looks()).answer(
        ChatRequest(message="결혼식 하객룩 두 개 보여줘", locale="ko", style_search=True)
    )
    assert response.style_candidates == []
    assert "차분하게 조절해 보세요" in response.answer


@pytest.mark.anyio
async def test_unmatched_look_request_can_offer_general_advice_without_invented_look():
    model = Model([], intro="차분한 색으로 균형을 맞춰 보세요.")
    response = await ChatService(None, model, Looks()).answer(
        ChatRequest(message="결혼식 하객룩 메이크업 추천해줘", locale="ko", style_search=True)
    )
    assert response.style_candidates == []
    assert "차분한 색으로 균형을 맞춰 보세요" in response.answer
    assert "Briefly explain one practical makeup adjustment" in model.intro_messages[0]["content"]


@pytest.mark.anyio
@pytest.mark.parametrize("exclusion", ["", "스모키는 제외하고 "])
async def test_requested_mood_finds_at_most_two_registered_references(exclusion):
    class RegisteredLooks(StyleCatalog):
        async def fetch_style_looks(self):
            return [
                video().model_copy(update={"id": f"look-{i}", "title": title})
                for i, title in enumerate(("스모키 눈확장", "풀뱅 레드립", "글램 메이크업"))
            ]

        async def fetch_looks(self):
            return []

    mood = "강한 스타일"
    model = Model(
        [],
        changes=[{"slot": "mood", "action": "set", "value": mood, "evidence": mood}],
        mood_matches=[
            {"index": 0, "match": "없는 제목", "mood": mood},
            {"index": 1, "match": "레드립", "mood": mood},
            {"index": 2, "match": "글램", "mood": mood},
        ],
        intro="두 가지로 보여드릴게요.",
    )
    request = ChatRequest(
        message=f"{exclusion}{mood} 메이크업 두 개만 보여줘",
        locale="ko",
        style_search=True,
        style_conditions=[],
    )
    response = await ChatService(None, model, RegisteredLooks()).answer(request)
    assert [candidate.look_id for candidate in response.style_candidates] == (
        [] if exclusion else ["look-1", "look-2"]
    )
    assert "보여드릴게요" not in response.answer


@pytest.mark.anyio
async def test_explicit_two_look_limit_caps_real_candidates():
    class ThreeLooks(Looks):
        async def fetch_looks(self):
            return [
                CatalogLook(id=f"daily-{i}", title="출근 룩", tags=[], items=[]) for i in range(2)
            ]

    service = ChatService(None, Model([0, 1, 2]), ThreeLooks())
    response = await service.answer(
        ChatRequest(message="출근 룩 두 개만 보여줘", locale="ko", style_search=True)
    )
    assert len(response.style_candidates) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("indexes", [[0], []])
async def test_other_look_excludes_selection_from_model_and_fallback(indexes):
    model = Model(indexes)
    request = ChatRequest.model_validate(
        {
            "message": "다른 룩 추천해줘",
            "locale": "ko",
            "styleSearch": True,
            "excludedStyle": {"kind": "video", "lookId": "ST-A"},
            "styleConditions": [{"slot": "occasion", "value": "출근"}],
        }
    )
    response = await ChatService(None, model, Looks()).answer(request)
    assert [(item.kind, item.look_id) for item in response.style_candidates] == [
        ("catalog", "daily")
    ]
    assert "출근 SYNTHETIC style" not in model.messages[0]["content"]


@pytest.mark.anyio
async def test_other_look_without_alternatives_reports_empty():
    class OnlySelected(Looks):
        async def fetch_looks(self):
            return []

    request = ChatRequest.model_validate(
        {
            "message": "다른 룩 추천해줘",
            "locale": "ko",
            "styleSearch": True,
            "excludedStyle": {"kind": "video", "lookId": "ST-A"},
        }
    )
    response = await ChatService(None, Model([]), OnlySelected()).answer(request)
    assert response.style_candidates == []
    assert "다른 룩을 찾지 못했어요" in response.answer


@pytest.mark.anyio
async def test_candidates_are_catalog_facts_and_previous_conditions_reach_model():
    model = Model([1, 0], adjustments=["softer_eye", "stronger_lip"])
    request = ChatRequest.model_validate(
        {
            "message": "눈은 덜 진하게 하고 립을 강조하고 싶어",
            "locale": "ko",
            "requestType": "style_consultation",
            "styleSearch": True,
            "recentMessages": [
                {"id": "u1", "role": "user", "text": "내일 출근할 때 자연스럽게"},
                {"id": "a1", "role": "assistant", "text": "이전 응답"},
            ],
        }
    )
    response = await ChatService(None, model, Looks()).answer(request)
    assert [(item.kind, item.look_id) for item in response.style_candidates] == [
        ("catalog", "daily"),
        ("video", "ST-A"),
    ]
    assert "영상에서 확인" in response.answer
    assert "일반적인 조절 팁" in response.answer
    assert any("내일 출근" in item["content"] for item in model.messages)
    assert not any(item["content"] == "이전 응답" for item in model.messages)


@pytest.mark.anyio
@pytest.mark.parametrize("indexes", [[9], [0, 0], ["0"], [-1]])
async def test_invalid_model_selection_fails_without_inventing_a_look(indexes):
    with pytest.raises(ApiError) as exc:
        await ChatService(None, Model(indexes), Looks()).answer(
            ChatRequest(message="룩 추천", styleSearch=True)
        )
    assert exc.value.code == "style_search_unavailable"


@pytest.mark.anyio
async def test_empty_and_previous_candidates_are_not_replaced_by_a_guess():
    model = Model([])
    service = ChatService(None, model, Looks())
    empty = await service.answer(ChatRequest(message="룩 추천", styleSearch=True))
    assert empty.style_candidates == [] and empty.style_status == "not_found"
    previous = await service.answer(
        ChatRequest.model_validate(
            {
                "message": "아까 추천한 룩",
                "locale": "ko",
                "styleSearch": True,
                "previousStyleCandidates": [
                    {"kind": "video", "lookId": "ST-A"},
                    {"kind": "video", "lookId": "missing"},
                ],
            }
        )
    )
    assert [(look.kind, look.look_id) for look in previous.style_candidates] == [("video", "ST-A")]
    assert "선택" in previous.answer


@pytest.mark.anyio
async def test_model_cannot_suggest_unrelated_or_fabricated_evidence():
    result = await ChatService(None, Model([0], match="출근"), Looks()).answer(
        ChatRequest(message="결혼식 룩 추천", locale="ko", styleSearch=True)
    )
    assert result.style_candidates == []
    assert "찾지 못했어요" in result.answer


@pytest.mark.anyio
async def test_separate_occasions_keep_direct_title_matches_without_visual_tags():
    class OccasionLooks(StyleCatalog):
        async def fetch_style_looks(self):
            return [topic_look("office", "출근 메이크업"), topic_look("interview", "면접 메이크업")]

        async def fetch_looks(self):
            return []

        async def fetch_look_tags(self, ids):
            raise AssertionError("Occasion matching must not fetch visual tags")

    model = Model(
        [],
        changes=[
            {"slot": "occasion", "action": "set", "evidence": "출근", "value": "출근"},
            {"slot": "occasion", "action": "add", "evidence": "면접", "value": "면접"},
        ],
        mood_matches=[
            {"index": 0, "match": "출근", "topic": "출근"},
            {"index": 1, "match": "면접", "topic": "면접"},
        ],
    )
    response = await ChatService(None, model, OccasionLooks()).answer(
        ChatRequest(
            message="출근 룩과 면접 룩 각각 하나씩 보여줘",
            locale="ko",
            style_search=True,
            style_conditions=[],
        )
    )
    assert [(candidate.look_id, candidate.topic) for candidate in response.style_candidates] == [
        ("office", "출근"),
        ("interview", "면접"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "tag_state", ["missing", "unreviewed", "wrong_part", "wrong_rubric", "error", "timeout"]
)
@pytest.mark.parametrize(
    "title,match",
    [
        ("화보 메이크업", "화보"),
        ("눈화장 화보 메이크업", "눈화장"),
    ],
)
async def test_related_topic_requires_reviewed_matching_emphasis(tag_state, title, match):
    class RelatedLooks(ReviewedTopicLooks):
        async def fetch_style_looks(self):
            return [topic_look("eye", title)]

        async def fetch_looks(self):
            return []

        async def fetch_look_tags(self, ids):
            if tag_state == "missing":
                return []
            if tag_state == "error":
                raise UpstreamError("unavailable")
            if tag_state == "timeout":
                raise TimeoutError("timed out")
            return [
                CatalogLookTag(
                    video_id="VIDEO-eye",
                    youtube_id="eye",
                    review_status="ai_merged" if tag_state == "unreviewed" else "user_reviewed",
                    rubric_version="other" if tag_state == "wrong_rubric" else "look-comparison-v3",
                    attributes={
                        "primary_emphasis": ["lips" if tag_state == "wrong_part" else "eyes"]
                    },
                )
            ]

    model = Model(
        [],
        changes=TOPIC_CHANGES,
        mood_matches=[
            {"index": 0, "match": match, "topic": "눈화장", "topic_slot": "eyes"},
        ],
    )
    response = await ChatService(None, model, RelatedLooks()).answer(
        ChatRequest(
            message="눈화장이 강조된 룩이랑 립이 강조된 룩이랑 각각 하나씩 보여줘",
            locale="ko",
            style_search=True,
            style_conditions=[],
        )
    )
    assert response.style_candidates == []
    assert response.style_status == "clarification"


@pytest.mark.anyio
async def test_body_part_related_titles_are_labelled_as_unverified_references():
    class RelatedLooks(ReviewedTopicLooks):
        async def fetch_style_looks(self):
            return [
                topic_look("eye", "스모키 눈확장 메이크업"),
                topic_look("lip", "레드립 사진 메이크업"),
            ]

        async def fetch_looks(self):
            return []

    model = Model(
        [],
        changes=TOPIC_CHANGES,
        mood_matches=[
            {"index": 0, "match": "눈확장", "topic": "눈화장", "topic_slot": "eyes"},
            {"index": 1, "match": "레드립", "topic": "립이", "topic_slot": "lips"},
        ],
    )
    response = await ChatService(None, model, RelatedLooks()).answer(
        ChatRequest(
            message="눈화장이 강조된 룩이랑 립이 강조된 룩이랑 각각 하나씩 보여줘",
            locale="ko",
            style_search=True,
            style_conditions=[],
        )
    )
    assert [(c.look_id, c.match_type, c.topic) for c in response.style_candidates] == [
        ("eye", "related", "눈화장"),
        ("lip", "related", "립이"),
    ]
    assert "실제 눈·립 표현은 영상에서 확인" in response.answer


@pytest.mark.anyio
async def test_selected_topic_references_are_not_displaced_by_fallback_matches():
    class RelatedLooks(ReviewedTopicLooks):
        async def fetch_style_looks(self):
            return [topic_look(f"fallback-{i}", "눈화장 기본 룩") for i in range(3)] + [
                topic_look("eye", "스모키 눈확장 메이크업"),
                topic_look("lip", "레드립 사진 메이크업"),
            ]

        async def fetch_looks(self):
            return []

    model = Model(
        [],
        changes=TOPIC_CHANGES,
        mood_matches=[
            {"index": 3, "match": "눈확장", "topic": "눈화장", "topic_slot": "eyes"},
            {"index": 4, "match": "레드립", "topic": "립이", "topic_slot": "lips"},
        ],
    )
    response = await ChatService(None, model, RelatedLooks()).answer(
        ChatRequest(
            message="눈화장이 강조된 룩이랑 립이 강조된 룩이랑 각각 하나씩 보여줘",
            locale="ko",
            style_search=True,
            style_conditions=[],
        )
    )
    assert [(c.look_id, c.topic) for c in response.style_candidates[:2]] == [
        ("eye", "눈화장"),
        ("lip", "립이"),
    ]
    assert len(response.style_candidates) == 2
    assert all(c.match_type == "related" for c in response.style_candidates[:2])


@pytest.mark.anyio
@pytest.mark.parametrize("count", ["각각 두 개씩", "두 개씩", "각각 2개"])
async def test_per_topic_count_spreads_verified_candidates_between_topics(count):
    class RelatedLooks(ReviewedTopicLooks):
        async def fetch_style_looks(self):
            return [
                topic_look("eye-a", "눈화장 첫 번째 룩"),
                topic_look("eye-b", "눈화장 두 번째 룩"),
                topic_look("lip", "레드립 메이크업"),
            ]

        async def fetch_looks(self):
            return []

    model = Model(
        [],
        changes=TOPIC_CHANGES,
        mood_matches=[
            {"index": 0, "match": "눈화장", "topic": "눈화장", "topic_slot": "eyes"},
            {"index": 1, "match": "눈화장", "topic": "눈화장", "topic_slot": "eyes"},
            {"index": 2, "match": "레드립", "topic": "립이", "topic_slot": "lips"},
        ],
    )
    response = await ChatService(None, model, RelatedLooks()).answer(
        ChatRequest(
            message=f"눈화장이 강조된 룩이랑 립이 강조된 룩 {count} 보여줘",
            locale="ko",
            style_search=True,
            style_conditions=[],
        )
    )
    assert [(c.look_id, c.topic) for c in response.style_candidates] == [
        ("eye-a", "눈화장"),
        ("lip", "립이"),
        ("eye-b", "눈화장"),
    ]
    assert "모두 확인되지 않았을 수" in response.answer


@pytest.mark.anyio
async def test_per_topic_count_does_not_guess_an_unverified_topic():
    model = Model([], mood_matches=[{"index": 0, "match": "출근", "topic": "없는 요청"}])
    response = await ChatService(None, model, Looks()).answer(
        ChatRequest(
            message="출근 룩과 면접 룩 각각 하나씩 보여줘",
            locale="ko",
            style_search=True,
            style_conditions=[],
        )
    )
    assert response.style_candidates == []
    assert response.style_status == "clarification"
    assert "항목별 후보를 구분하지 못했어요" in response.answer
    assert model.intro_messages is None


@pytest.mark.parametrize("message", ["21개씩", "열한개씩", "3개만 보여줘"])
def test_per_topic_count_does_not_match_part_of_another_count(message):
    from app.services.style_search_service import _PER_TOPIC_LIMIT

    assert _PER_TOPIC_LIMIT.search(message) is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "message,topic,match",
    [
        ("눈화장 룩 추천", "없는 내용", "출근"),
        ("출근 룩 추천", "출근", "없는 제목"),
        ("출근 말고 다른 룩", "출근", "출근"),
        ("결혼식 하객 룩", "결혼식", "출근"),
    ],
)
async def test_related_reference_rejects_ungrounded_excluded_or_unrelated_pairs(
    message, topic, match
):
    model = Model([], mood_matches=[{"index": 0, "match": match, "topic": topic}])
    result = await ChatService(None, model, Looks()).answer(
        ChatRequest(message=message, locale="ko", style_search=True, style_conditions=[])
    )
    assert not any(c.match_type == "related" for c in result.style_candidates)


@pytest.mark.anyio
async def test_excluded_word_is_not_recommended_even_if_model_selects_it():
    response = await ChatService(None, Model([0], match="출근"), Looks()).answer(
        ChatRequest(
            message="출근 말고 다른 룩", locale="ko", style_search=True, style_conditions=[]
        )
    )
    assert response.style_candidates == []


@pytest.mark.anyio
async def test_excluded_previous_condition_is_not_restored_by_an_unchanged_model_response():
    response = await ChatService(None, Model([0], match="출근"), Looks()).answer(
        ChatRequest.model_validate(
            {
                "message": "출근 말고 다른 룩",
                "locale": "ko",
                "styleSearch": True,
                "styleConditions": [{"slot": "occasion", "value": "출근"}],
            }
        )
    )
    assert response.style_candidates == []
    assert response.style_status == "clarification"
    assert "제외할 조건" in response.answer


@pytest.mark.anyio
async def test_new_positive_condition_can_match_when_an_old_one_is_excluded():
    class DateLooks(Looks):
        async def fetch_style_looks(self):
            return [video().model_copy(update={"title": "데이트 룩"})]

        async def fetch_looks(self):
            return []

    model = Model(
        [0],
        match="데이트",
        changes=[
            {
                "slot": "occasion",
                "action": "set",
                "value": "데이트",
                "evidence": "출근 말고 데이트",
            }
        ],
    )
    response = await ChatService(None, model, DateLooks()).answer(
        ChatRequest.model_validate(
            {
                "message": "출근 말고 데이트 룩",
                "locale": "ko",
                "styleSearch": True,
                "styleConditions": [{"slot": "occasion", "value": "출근"}],
            }
        )
    )
    assert [candidate.title for candidate in response.style_candidates] == ["데이트 룩"]


@pytest.mark.anyio
async def test_direct_metadata_candidates_do_not_depend_on_model_selection():
    request = ChatRequest.model_validate(
        {
            "message": "내일 출근할 때 자연스러운 메이크업을 추천해줘.",
            "locale": "ko",
            "styleSearch": True,
            "styleConditions": [],
        }
    )
    result = await ChatService(None, Model([]), Looks()).answer(request)
    assert [(c.look_id, c.match) for c in result.style_candidates] == [
        ("ST-A", "출근"),
        ("daily", "출근"),
    ]


@pytest.mark.anyio
async def test_fallback_uses_active_conditions_and_never_restores_removed_ones():
    service = ChatService(None, Model([]), Looks())
    request = ChatRequest.model_validate(
        {
            "message": "눈은 덜 진하게 해줘",
            "locale": "ko",
            "styleSearch": True,
            "styleConditions": [{"slot": "occasion", "value": "출근할 때"}],
            "recentMessages": [{"id": "old", "role": "user", "text": "출근 룩"}],
        }
    )
    assert len((await service.answer(request)).style_candidates) == 2
    request.message = "출근은 빼줘"
    service = ChatService(
        None,
        Model([], changes=[{"slot": "occasion", "action": "remove", "evidence": "출근은 빼줘"}]),
        Looks(),
    )
    assert (await service.answer(request)).style_candidates == []


@pytest.mark.anyio
async def test_fallback_does_not_recommend_from_negated_or_generic_words():
    service = ChatService(None, Model([]), Looks())
    for message in ("출근 말고 데이트 룩 추천", "메이크업 추천해줘"):
        result = await service.answer(
            ChatRequest(message=message, locale="ko", styleSearch=True, styleConditions=[])
        )
        assert result.style_candidates == []


@pytest.mark.anyio
async def test_condition_changes_keep_unrelated_and_cannot_restore_removed_occasion():
    changes = [{"slot": "occasion", "action": "remove", "evidence": "출근은 빼줘", "value": None}]
    result = await ChatService(
        None, Model([0], changes=changes, intro="자연스러운 느낌을 유지할게요."), Looks()
    ).answer(
        ChatRequest.model_validate(
            {
                "message": "출근은 빼줘",
                "locale": "ko",
                "styleSearch": True,
                "styleConditions": [
                    {"slot": "occasion", "value": "출근"},
                    {"slot": "mood", "value": "자연스러운"},
                ],
                "recentMessages": [
                    {"id": "old", "role": "user", "text": "출근할 때 자연스러운 화장"}
                ],
            }
        )
    )
    assert [(item.slot, item.value) for item in result.style_conditions] == [("mood", "자연스러운")]
    assert result.style_candidates == []
    assert "자연스러운 느낌을 유지할게요" in result.answer
    assert "일반적인 조절 팁" not in result.answer


@pytest.mark.anyio
async def test_ungrounded_condition_changes_are_rejected():
    changes = [{"slot": "occasion", "action": "set", "evidence": "데이트", "value": "데이트"}]
    with pytest.raises(ApiError):
        await ChatService(None, Model([], changes=changes), Looks()).answer(
            ChatRequest(message="출근 추천", locale="ko", styleSearch=True, styleConditions=[])
        )


@pytest.mark.anyio
async def test_empty_conditions_never_restore_a_deleted_condition_from_history():
    request = ChatRequest.model_validate(
        {
            "message": "다른 분위기로 추천해줘",
            "locale": "ko",
            "styleSearch": True,
            "styleConditions": [],
            "recentMessages": [
                {"id": "old", "role": "user", "text": "출근 룩 추천해줘"},
                {"id": "remove", "role": "user", "text": "출근 조건은 빼줘"},
            ],
        }
    )
    result = await ChatService(None, Model([0]), Looks()).answer(request)
    assert result.style_conditions == []
    assert result.style_candidates == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("previous_occasion", "expected"),
    [
        ("결혼식 하객룩", "결혼식 하객룩 · 봄 야외"),
        ("결혼식 하객룩" * 14, "결혼식 하객룩" * 14),
    ],
)
async def test_occasion_detail_keeps_existing_purpose(previous_occasion, expected):
    changes = [
        {"slot": "occasion", "action": "add", "evidence": "봄 야외 결혼식", "value": "봄 야외"}
    ]
    request = ChatRequest.model_validate(
        {
            "message": "봄 야외 결혼식이면 뭐가 달라?",
            "locale": "ko",
            "styleSearch": True,
            "styleConditions": [
                {"slot": "occasion", "value": previous_occasion},
                {"slot": "mood", "value": "단정한"},
            ],
        }
    )
    result = await ChatService(None, Model([], changes=changes), Looks()).answer(request)

    assert {c.slot: c.value for c in result.style_conditions} == {
        "occasion": expected,
        "mood": "단정한",
    }


@pytest.mark.anyio
async def test_replacing_an_occasion_cannot_match_the_old_one():
    changes = [
        {"slot": "occasion", "action": "set", "evidence": "출근 말고 데이트", "value": "데이트"}
    ]
    request = ChatRequest.model_validate(
        {
            "message": "출근 말고 데이트로 바꿔줘",
            "locale": "ko",
            "styleSearch": True,
            "styleConditions": [
                {"slot": "occasion", "value": "출근"},
                {"slot": "mood", "value": "자연스러운"},
            ],
        }
    )
    result = await ChatService(None, Model([0], changes=changes), Looks()).answer(request)
    assert {c.slot: c.value for c in result.style_conditions} == {
        "occasion": "데이트",
        "mood": "자연스러운",
    }
    assert result.style_candidates == []


@pytest.mark.anyio
async def test_generated_text_cannot_claim_video_or_product_facts():
    result = await ChatService(
        None, Model([0], intro="영상에서 이 제품을 사용했어요."), Looks()
    ).answer(ChatRequest(message="출근 추천", locale="ko", styleSearch=True))
    assert "이 제품을 사용" not in result.answer
    assert result.style_candidates[0].look_id == "ST-A"


@pytest.mark.anyio
async def test_compare_uses_real_candidates_and_handles_missing_second():
    request = ChatRequest.model_validate(
        {
            "message": "첫 번째와 두 번째 차이",
            "locale": "ko",
            "styleSearch": True,
            "styleCompare": True,
            "previousStyleCandidates": [
                {"kind": "video", "lookId": "ST-A"},
                {"kind": "catalog", "lookId": "daily"},
            ],
        }
    )
    result = await ChatService(None, Model([]), Looks()).answer(request)
    assert "출근 SYNTHETIC style" in result.answer and "출근 Daily look" in result.answer
    assert "실제 메이크업 특징은 미확인" in result.answer and result.style_candidates is None
    request.previous_style_candidates = request.previous_style_candidates[:1]
    result = await ChatService(None, Model([]), Looks()).answer(request)
    assert "두 개 이상 없어요" in result.answer


@pytest.mark.anyio
async def test_compare_only_requested_positions_and_keep_original_numbers():
    class ThreeLooks(Looks):
        async def fetch_looks(self):
            return [
                CatalogLook(id="one", title="첫 룩", tags=["데일리"], items=[]),
                CatalogLook(id="two", title="둘 룩", tags=["여름"], items=[]),
            ]

    request = ChatRequest.model_validate(
        {
            "message": "첫 번째랑 두 번째 차이 알려줘",
            "locale": "ko",
            "styleSearch": True,
            "styleCompare": True,
            "previousStyleCandidates": [
                {"kind": "video", "lookId": "ST-A"},
                {"kind": "catalog", "lookId": "one"},
                {"kind": "catalog", "lookId": "two"},
            ],
        }
    )
    service = ChatService(None, Model([]), ThreeLooks())
    result = await service.answer(request)
    assert "1. 출근 SYNTHETIC style" in result.answer
    assert "2. 첫 룩" in result.answer and "둘 룩" not in result.answer
    request.message = "compare first and third"
    result = await service.answer(request)
    assert "1. 출근 SYNTHETIC style" in result.answer and "3. 둘 룩" in result.answer
    assert "첫 룩" not in result.answer
    request.previous_style_candidates = request.previous_style_candidates[:2]
    result = await service.answer(request)
    assert "두 개 이상 없어요" in result.answer


@pytest.mark.anyio
async def test_previous_looks_name_the_current_selection_separately():
    request = ChatRequest.model_validate(
        {
            "message": "아까 추천한 룩",
            "locale": "ko",
            "styleSearch": True,
            "previousStyleCandidates": [
                {"kind": "video", "lookId": "ST-A"},
                {"kind": "catalog", "lookId": "daily"},
            ],
            "previousStyleSelection": {"kind": "video", "lookId": "ST-A"},
        }
    )
    result = await ChatService(None, Model([]), Looks()).answer(request)
    assert "현재 선택한 룩" in result.answer and "출근 SYNTHETIC style" in result.answer
    assert [look.look_id for look in result.style_candidates] == ["ST-A", "daily"]


@pytest.mark.anyio
async def test_catalog_failure_is_retryable_error():
    class Failed(Looks):
        async def fetch_style_looks(self):
            raise UpstreamError("unavailable")

    with pytest.raises(ApiError) as exc:
        await ChatService(None, Model([0]), Failed()).answer(
            ChatRequest(message="룩 추천", styleSearch=True)
        )
    assert exc.value.code == "style_search_unavailable"


def test_chat_http_search_then_selected_recipe(client):
    client.app.dependency_overrides[get_chat_service] = lambda: ChatService(
        None, Model([0]), Looks()
    )
    headers = {"X-Vishue-Anonymous-Id": "guest-session-id-0123456789-abcdefghijk"}
    search = client.post(
        "/api/chat",
        headers=headers,
        json={"message": "출근 룩 추천", "locale": "ko", "styleSearch": True},
    )
    assert search.status_code == 200
    candidate = search.json()["styleCandidates"][0]
    assert (candidate["kind"], candidate["lookId"]) == ("video", "ST-A")
    recipe = client.post(
        "/api/chat",
        headers=headers,
        json={
            "message": "이 룩의 두 번째 단계",
            "locale": "ko",
            "requestType": "style_consultation",
            "styleContext": {
                "kind": candidate["kind"],
                "lookId": candidate["lookId"],
                "currentStep": 0,
            },
        },
    )
    assert recipe.status_code == 200
    assert recipe.json()["styleRecipe"]["lookId"] == candidate["lookId"]
    assert recipe.json()["styleContext"]["currentStep"] == 1
    assert recipe.json()["styleRecipe"]["basis"] == "video_metadata"
