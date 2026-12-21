"""Tests for AI stream title generation, retry backoff, BGG context, and style coaching."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from unittest.mock import MagicMock

import pytest
import requests
from requests.structures import CaseInsensitiveDict

from bgstats_nfc.models import (
    PlaySession,
    SessionPlayer,
    StreamTitleStyleGuide,
    StyleGuideRefinement,
    SuggestedStreamTitle,
)
from bgstats_nfc.services.ai_titles import (
    GEMINI_API_BASE,
    TWITCH_TITLE_MAX_CHARS,
    StreamTitleGenerator,
    TitleTaskDispatcher,
    filter_out_ai_titles,
    sanitize_stream_title,
)
from bgstats_nfc.services.bgg import BggClient, BggGameDetails
from bgstats_nfc.services.twitch import TwitchClient


def _mock_http_response(
    status_code: int,
    json_body: object,
    headers: dict[str, str] | CaseInsensitiveDict[str] | None = None,
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body
    resp.headers = headers if headers is not None else CaseInsensitiveDict()
    return resp


def _title_response(text: str) -> MagicMock:
    return _mock_http_response(
        200,
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {"thought": True, "text": "Internal reasoning draft"},
                            {"text": text},
                        ]
                    }
                }
            ]
        },
    )


def _sample_session() -> PlaySession:
    return PlaySession(
        session_id="s-ai-1",
        game_name="Cascadia",
        bgg_id=295947,
        source_game_id="src-cascadia",
        board="Standard",
        comments="Rematch night!",
        players=[
            SessionPlayer(name="Dan", source_player_id="p1"),
            SessionPlayer(name="Alex", source_player_id="p2"),
        ],
    )


def test_sanitize_stream_title() -> None:
    assert sanitize_stream_title(None) is None
    assert sanitize_stream_title("   \n\t  ") is None
    assert sanitize_stream_title('"Friday Night Cascadia!"\nExtra line ignored') == (
        "Friday Night Cascadia!"
    )
    assert sanitize_stream_title("Suggested Stream Title: 'Tile  Drafting   Chaos'") == (
        "Tile Drafting Chaos"
    )
    assert sanitize_stream_title("Title: `Cozy Cascadia`") == "Cozy Cascadia"
    assert sanitize_stream_title('""') is None

    long_title = " ".join(["Cascadia"] * 30)
    cleaned = sanitize_stream_title(long_title)
    assert cleaned is not None
    assert len(cleaned) <= TWITCH_TITLE_MAX_CHARS
    assert cleaned.endswith("...")
    assert not cleaned.endswith(" ...")


def test_generator_disabled_or_missing_key_makes_no_calls() -> None:
    http = MagicMock(spec=requests.Session)
    twitch = MagicMock(spec=TwitchClient)
    bgg = MagicMock(spec=BggClient)

    gen_disabled = StreamTitleGenerator(
        enabled_provider=lambda: False,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        twitch_client=twitch,
        bgg_client=bgg,
        http_session=http,
    )
    assert gen_disabled.generate_titles(_sample_session()) == []

    gen_no_key = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: None,
        gemini_model_provider=lambda: "gemini-helium",
        twitch_client=twitch,
        bgg_client=bgg,
        http_session=http,
    )
    assert gen_no_key.generate_titles(_sample_session()) == []
    twitch.get_recent_stream_titles.assert_not_called()
    bgg.resolve_game_details.assert_not_called()
    http.post.assert_not_called()


def test_generates_single_title_without_provider_names() -> None:
    http = MagicMock(spec=requests.Session)
    http.post.return_value = _title_response(
        '"Title: Bears & Salmon in Cascadia!"\nExtra line ignored'
    )
    twitch = MagicMock(spec=TwitchClient)
    twitch.get_recent_stream_titles.return_value = [
        "Friday Board Games | !bgg",
        "Wingspan Rematch | !bgg",
    ]

    gen = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-secret",
        gemini_model_provider=lambda: "gemini-helium",
        twitch_client=twitch,
        http_session=http,
    )

    results = gen.generate_titles(_sample_session())
    assert results == [
        SuggestedStreamTitle(title="Bears & Salmon in Cascadia!"),
    ]
    assert results[0].provider == ""

    twitch.get_recent_stream_titles.assert_called_once_with(limit=10)
    http.post.assert_called_once()
    post_call = http.post.call_args
    assert post_call.args[0] == f"{GEMINI_API_BASE}/gemini-helium:generateContent"
    assert post_call.kwargs["headers"]["x-goog-api-key"] == "gem-secret"
    gen_cfg = post_call.kwargs["json"]["generationConfig"]
    assert gen_cfg["maxOutputTokens"] == 1024
    assert "responseSchema" not in gen_cfg
    assert gen_cfg["thinkingConfig"] == {"thinkingLevel": "LOW"}

    prompt_text = post_call.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert "Game: Cascadia" in prompt_text
    assert "Dan, Alex" in prompt_text
    assert "Board/Map: Standard" in prompt_text
    assert "Friday Board Games | !bgg" in prompt_text
    assert "Wingspan Rematch | !bgg" in prompt_text


def test_twitch_error_resilience() -> None:
    http = MagicMock(spec=requests.Session)
    http.post.return_value = _title_response("Plain Title One\nPlain Title Two")
    twitch = MagicMock(spec=TwitchClient)
    twitch.get_recent_stream_titles.side_effect = RuntimeError("twitch down")

    gen = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        twitch_client=twitch,
        http_session=http,
    )
    assert gen.generate_titles(_sample_session()) == [
        SuggestedStreamTitle(title="Plain Title One"),
    ]


def test_filter_out_ai_titles_handles_case_and_punctuation() -> None:
    candidates = [
        "Friday Board Games | !bgg",
        "Nova: Bears & Salmon!",
        "nova bears and salmon",
        "Cozy Cascadia Night!!",
        "friday board games | !bgg",
        "Brand New Human Title",
    ]
    past_ai = [
        "Nova - Bears & Salmon",
        "Cozy Cascadia Night",
    ]
    assert filter_out_ai_titles(candidates, past_ai) == [
        "Friday Board Games | !bgg",
        "nova bears and salmon",
        "Brand New Human Title",
    ]


def test_style_guide_anchors_prompt_and_skips_twitch_when_pinned() -> None:
    http = MagicMock(spec=requests.Session)
    http.post.return_value = _title_response("Cozy Friday Cascadia | !bgg")
    twitch = MagicMock(spec=TwitchClient)
    guide = StreamTitleStyleGuide(
        voice_rules="Keep it chill. End with | !bgg.",
        example_titles=[
            "Friday Board Games - Wingspan | !bgg",
            "Relaxed Tile Night - Azul | !bgg",
        ],
        avoid_phrases=["Showdown", "Chaos"],
        use_twitch_history=False,
        avoid_recent_ai_repeats=True,
    )

    gen = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        twitch_client=twitch,
        style_guide_provider=lambda: guide,
        recent_ai_titles_provider=lambda: ["Ultimate Cascadia Showdown!"],
        http_session=http,
    )

    results = gen.generate_titles(_sample_session())
    assert results == [SuggestedStreamTitle(title="Cozy Friday Cascadia | !bgg")]
    twitch.get_recent_stream_titles.assert_not_called()

    prompt_text = http.post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert "Keep it chill. End with | !bgg." in prompt_text
    assert "Words, cliches, or patterns to avoid: Showdown, Chaos" in prompt_text
    assert "Friday Board Games - Wingspan | !bgg" in prompt_text
    assert "Relaxed Tile Night - Azul | !bgg" in prompt_text
    assert "Recent AI-generated titles (do NOT repeat" in prompt_text
    assert "Ultimate Cascadia Showdown!" in prompt_text

    # When use_twitch_history=True, VOD titles are fetched and AI matches filtered out
    twitch.get_recent_stream_titles.return_value = [
        "Ultimate Cascadia Showdown!",
        "Sunday Strategy Night | !bgg",
    ]
    guide_blend = guide.model_copy(
        update={"use_twitch_history": True, "avoid_recent_ai_repeats": False}
    )
    gen_blend = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        twitch_client=twitch,
        style_guide_provider=lambda: guide_blend,
        recent_ai_titles_provider=lambda: ["Ultimate Cascadia Showdown"],
        http_session=http,
    )
    gen_blend.generate_titles(_sample_session())
    twitch.get_recent_stream_titles.assert_called_once_with(limit=10)
    blend_prompt = http.post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert "Sunday Strategy Night | !bgg" in blend_prompt
    assert "Ultimate Cascadia Showdown!" not in blend_prompt
    assert "Recent AI-generated titles" not in blend_prompt


def test_style_guide_override_bypasses_provider() -> None:
    http = MagicMock(spec=requests.Session)
    http.post.return_value = _title_response("Override Cascadia | !bgg")
    provider_called = False

    def _provider() -> StreamTitleStyleGuide:
        nonlocal provider_called
        provider_called = True
        return StreamTitleStyleGuide(voice_rules="Saved rule should be ignored.")

    override = StreamTitleStyleGuide(
        voice_rules="Use unsaved override rule.",
        example_titles=["Override Example | !bgg"],
    )
    gen = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        style_guide_provider=_provider,
        http_session=http,
    )

    results = gen.generate_titles(_sample_session(), style_guide_override=override)
    assert results == [SuggestedStreamTitle(title="Override Cascadia | !bgg")]
    assert provider_called is False
    prompt_text = http.post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert "Use unsaved override rule." in prompt_text
    assert "Override Example | !bgg" in prompt_text
    assert "Saved rule should be ignored." not in prompt_text


def test_gemini_retries_only_transient_errors() -> None:
    sleeps: list[float] = []
    http = MagicMock(spec=requests.Session)
    http.post.side_effect = [
        _mock_http_response(
            503,
            {
                "error": {
                    "message": (
                        "This model is currently experiencing high demand. "
                        "Spikes in demand are usually temporary. Please try again later."
                    )
                }
            },
        ),
        _mock_http_response(
            429,
            {"error": {"message": "Rate limited"}},
            headers={"Retry-After": "2.5"},
        ),
        requests.Timeout("read timed out"),
        _title_response("Recovered Title | !bgg"),
    ]
    gen = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        http_session=http,
        gemini_max_attempts=4,
        sleep=sleeps.append,
        jitter_fn=lambda: 0.0,
    )
    results = gen.generate_titles(_sample_session())
    assert results == [SuggestedStreamTitle(title="Recovered Title | !bgg")]
    assert http.post.call_count == 4
    assert sleeps == [1.0, 2.5, 4.0]

    # Persistent 503 exhausts attempts cleanly and returns []
    sleeps.clear()
    http.reset_mock()
    http.post.side_effect = None
    http.post.return_value = _mock_http_response(503, {"error": {"message": "Still busy"}})
    gen_short = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        http_session=http,
        gemini_max_attempts=3,
        sleep=sleeps.append,
        jitter_fn=lambda: 0.0,
    )
    assert gen_short.generate_titles(_sample_session()) == []
    assert http.post.call_count == 3
    assert sleeps == [1.0, 2.0]

    # Non-transient HTTP errors (400, 401, 403, 404) are NEVER retried
    for permanent_status in (400, 401, 403, 404):
        sleeps.clear()
        http.reset_mock()
        http.post.side_effect = None
        http.post.return_value = _mock_http_response(
            permanent_status,
            {"error": {"message": f"Permanent {permanent_status}"}},
        )
        assert gen.generate_titles(_sample_session()) == []
        assert http.post.call_count == 1
        assert sleeps == []


def test_title_task_dispatcher_lambda_and_local_thread() -> None:
    lambda_mock = MagicMock()
    local_mock = MagicMock()
    disabled = TitleTaskDispatcher(
        enabled_provider=lambda: False,
        function_name_provider=lambda: "my-worker-fn",
        local_runner=local_mock,
        lambda_client=lambda_mock,
    )
    assert disabled.dispatch("s-1") is False
    lambda_mock.invoke.assert_not_called()
    local_mock.assert_not_called()

    aws_disp = TitleTaskDispatcher(
        enabled_provider=lambda: True,
        function_name_provider=lambda: "bgstats-title-worker",
        local_runner=local_mock,
        lambda_client=lambda_mock,
    )
    assert aws_disp.dispatch("s-abc") is True
    lambda_mock.invoke.assert_called_once_with(
        FunctionName="bgstats-title-worker",
        InvocationType="Event",
        Payload=json.dumps({"session_id": "s-abc"}).encode("utf-8"),
    )
    local_mock.assert_not_called()

    done = threading.Event()
    received: list[str] = []

    def _runner(sid: str) -> None:
        received.append(sid)
        done.set()

    local_disp = TitleTaskDispatcher(
        enabled_provider=lambda: True,
        function_name_provider=lambda: None,
        local_runner=_runner,
    )
    assert local_disp.dispatch("s-local") is True
    assert done.wait(timeout=2.0)
    assert received == ["s-local"]


def test_game_recent_titles_injected_deduped_and_filtered() -> None:
    http = MagicMock(spec=requests.Session)
    http.post.return_value = _title_response("Fresh Cascadia Angle | !bgg")
    twitch = MagicMock(spec=TwitchClient)
    twitch.get_recent_stream_titles.return_value = [
        "Old Cascadia Pun!",
        "Genuine Human Stream | !bgg",
    ]
    game_history = [f"Game Title {i}" for i in range(1, 13)]
    game_history[0] = "Old Cascadia Pun"

    guide = StreamTitleStyleGuide(
        use_twitch_history=True,
        avoid_recent_ai_repeats=True,
    )
    gen = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        twitch_client=twitch,
        style_guide_provider=lambda: guide,
        recent_ai_titles_provider=lambda: ["Old Cascadia Pun", "Other Game Title"],
        game_recent_titles_provider=lambda _s: game_history,
        http_session=http,
    )

    gen.generate_titles(_sample_session())
    prompt = http.post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert "Previous titles used for Cascadia (do NOT reuse" in prompt
    assert "- Old Cascadia Pun" in prompt
    assert "- Game Title 10" in prompt
    assert "Game Title 11" not in prompt
    assert "Genuine Human Stream | !bgg" in prompt
    assert "- Old Cascadia Pun!" not in prompt
    global_section = prompt.split("Recent AI-generated titles")[1]
    assert "- Other Game Title" in global_section
    assert "- Old Cascadia Pun" not in global_section

    # Disabled when avoid_recent_ai_repeats=False
    guide_off = guide.model_copy(update={"avoid_recent_ai_repeats": False})
    gen_off = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        style_guide_provider=lambda: guide_off,
        game_recent_titles_provider=lambda _s: game_history,
        http_session=http,
    )
    gen_off.generate_titles(_sample_session())
    prompt_off = http.post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert "Previous titles used for Cascadia" not in prompt_off

    # extra_recent_titles are prepended ahead of stored per-game titles
    gen_extra = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        style_guide_provider=lambda: guide,
        game_recent_titles_provider=lambda _s: ["Stored Older Title"],
        http_session=http,
    )
    gen_extra.generate_titles(
        _sample_session(),
        extra_recent_titles=["Which guy loves birds in Wingspan?"],
    )
    prompt_extra = http.post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert "- Which guy loves birds in Wingspan?\n- Stored Older Title" in prompt_extra


def test_refine_style_guide_high_effort_and_retries() -> None:
    sleeps: list[float] = []
    http = MagicMock(spec=requests.Session)
    payload_json = json.dumps(
        {
            "voice_rules": "Statements use plural guys; questions use singular guy.",
            "example_titles": [
                "Just some bird guys in Wingspan",
                "just some bird guys in wingspan",
                "Who gets crowned king guy in Westeros?",
            ],
            "avoid_phrases": ["Lone", "Chaos", "lone"],
            "summary": "Clarified plural statements vs singular questions.",
        }
    )
    http.post.side_effect = [
        _mock_http_response(503, {"error": {"message": "Temporary spike"}}),
        _mock_http_response(
            200,
            {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {"thought": True, "text": "Analyzing style rules..."},
                                {"text": f"```json\n{payload_json}\n```"},
                            ]
                        }
                    }
                ]
            },
        ),
    ]

    gen = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-coach-key",
        gemini_model_provider=lambda: "gemini-helium",
        gemini_coach_model_provider=lambda: "gemini-helium",
        http_session=http,
        sleep=sleeps.append,
        jitter_fn=lambda: 0.0,
    )

    result = gen.refine_style_guide(
        "Never say lone guy.",
        current_guide=StreamTitleStyleGuide(
            voice_rules="Old rule.",
            example_titles=["Old example"],
            avoid_phrases=["Epic"],
        ),
        last_sample_titles=["Just a lone bird guy in Wingspan"],
    )
    assert result == StyleGuideRefinement(
        voice_rules="Statements use plural guys; questions use singular guy.",
        example_titles=[
            "Just some bird guys in Wingspan",
            "Who gets crowned king guy in Westeros?",
        ],
        avoid_phrases=["Lone", "Chaos"],
        summary="Clarified plural statements vs singular questions.",
    )
    assert sleeps == [1.0]
    assert http.post.call_count == 2
    post_call = http.post.call_args
    assert post_call.args[0] == f"{GEMINI_API_BASE}/gemini-helium:generateContent"
    assert post_call.kwargs["timeout"] == 27.0
    gen_cfg = post_call.kwargs["json"]["generationConfig"]
    assert gen_cfg["maxOutputTokens"] == 16384
    assert gen_cfg["responseMimeType"] == "application/json"
    assert "responseSchema" in gen_cfg
    assert gen_cfg["thinkingConfig"] == {"thinkingLevel": "HIGH"}
    prompt = post_call.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert "Never say lone guy." in prompt
    assert "Just a lone bird guy in Wingspan" in prompt

    # Permanent 400 is NOT retried and raises RuntimeError
    sleeps.clear()
    http.reset_mock()
    http.post.side_effect = None
    http.post.return_value = _mock_http_response(400, {"error": {"message": "Bad schema"}})
    with pytest.raises(RuntimeError, match="HTTP 400"):
        gen.refine_style_guide("Fix it", current_guide=StreamTitleStyleGuide())
    assert http.post.call_count == 1
    assert sleeps == []

    # Blank instruction and missing API key raise ValueError with provider-agnostic copy
    with pytest.raises(ValueError, match="instruction"):
        gen.refine_style_guide("   ", current_guide=StreamTitleStyleGuide())

    gen_no_key = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: None,
    )
    with pytest.raises(ValueError, match="API key"):
        gen_no_key.refine_style_guide("Help", current_guide=StreamTitleStyleGuide())


def test_gemini_backoff_respects_case_insensitive_headers_retry_info_and_jitter() -> None:
    http_date = format_datetime(datetime.now(UTC) + timedelta(seconds=6), usegmt=True)
    sleeps: list[float] = []
    http = MagicMock(spec=requests.Session)
    http.post.side_effect = [
        _mock_http_response(
            503,
            {"error": {"message": "High demand"}},
            headers=CaseInsensitiveDict({"retry-after": "3"}),
        ),
        _mock_http_response(
            503,
            {
                "error": {
                    "message": "High demand",
                    "details": [
                        {
                            "@type": "type.googleapis.com/google.rpc.RetryInfo",
                            "retryDelay": "3.5s",
                        }
                    ],
                }
            },
        ),
        _mock_http_response(
            429,
            {"error": {"message": "Quota"}},
            headers=CaseInsensitiveDict({"Retry-After": http_date}),
        ),
        _mock_http_response(
            503,
            {"error": {"message": "Still busy"}},
            headers=CaseInsensitiveDict({"Retry-After": "0.5"}),
        ),
        _title_response("Recovered After Backoff"),
    ]
    gen = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        http_session=http,
        gemini_max_attempts=5,
        sleep=sleeps.append,
        jitter_fn=lambda: 0.0,
    )
    assert gen.generate_titles(_sample_session()) == [
        SuggestedStreamTitle(title="Recovered After Backoff"),
    ]
    assert sleeps[0] == 3.0
    assert sleeps[1] == 3.5
    assert 4.0 <= sleeps[2] <= 7.0
    assert sleeps[3] == 8.0

    # Positive jitter adds up to 25% above exponential floor
    jitter_sleeps: list[float] = []
    http.reset_mock()
    http.post.side_effect = [
        _mock_http_response(503, {"error": {"message": "High demand"}}),
        _mock_http_response(503, {"error": {"message": "High demand"}}),
        _title_response("Jittered Title"),
    ]
    gen_jitter = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        http_session=http,
        gemini_max_attempts=4,
        sleep=jitter_sleeps.append,
        jitter_fn=lambda: 1.0,
    )
    assert gen_jitter.generate_titles(_sample_session()) == [
        SuggestedStreamTitle(title="Jittered Title"),
    ]
    assert jitter_sleeps == [1.25, 2.5]


def test_refine_style_guide_multiple_503_retries_and_budget_stop() -> None:
    payload_json = json.dumps(
        {
            "voice_rules": "Keep it fun.",
            "example_titles": ["Bird guys in Wingspan"],
            "avoid_phrases": ["Chaos"],
            "summary": "Updated.",
        }
    )
    sleeps: list[float] = []
    http = MagicMock(spec=requests.Session)
    http.post.side_effect = [
        _mock_http_response(503, {"error": {"message": "High demand"}}),
        _mock_http_response(503, {"error": {"message": "High demand"}}),
        _mock_http_response(503, {"error": {"message": "High demand"}}),
        _mock_http_response(
            200,
            {"candidates": [{"content": {"parts": [{"text": payload_json}]}}]},
        ),
    ]
    gen = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-coach-key",
        gemini_coach_model_provider=lambda: "gemini-helium",
        http_session=http,
        sleep=sleeps.append,
        jitter_fn=lambda: 0.0,
    )
    refined = gen.refine_style_guide("Polish", current_guide=StreamTitleStyleGuide())
    assert refined.summary == "Updated."
    assert http.post.call_count == 4
    assert sleeps == [1.0, 2.0, 4.0]

    sleeps.clear()
    http.reset_mock()
    http.post.side_effect = None
    http.post.return_value = _mock_http_response(
        503,
        {"error": {"message": "High demand"}},
        headers=CaseInsensitiveDict({"Retry-After": "4"}),
    )
    gen_budget = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-coach-key",
        gemini_coach_model_provider=lambda: "gemini-helium",
        http_session=http,
        max_total_seconds=5.0,
        sleep=sleeps.append,
        jitter_fn=lambda: 0.0,
    )
    with pytest.raises(RuntimeError, match="HTTP 503"):
        gen_budget.refine_style_guide("Polish", current_guide=StreamTitleStyleGuide())
    assert http.post.call_count == 1
    assert sleeps == []
    assert http.post.call_args.kwargs["timeout"] <= 5.0


def test_bgg_game_details_injected_into_prompt_and_graceful_on_failure() -> None:
    http = MagicMock(spec=requests.Session)
    http.post.return_value = _title_response("The guys save humanity in Pandemic")

    coop_bgg = MagicMock(spec=BggClient)
    coop_bgg.resolve_game_details.return_value = BggGameDetails(
        bgg_id=30549,
        name="Pandemic",
        categories=["Medical"],
        mechanics=["Cooperative Game", "Hand Management"],
        is_cooperative=True,
        description="Save humanity from four outbreaks together.",
    )
    gen = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        bgg_client=coop_bgg,
        http_session=http,
    )
    session = _sample_session().model_copy(update={"game_name": "Pandemic", "bgg_id": 30549})
    assert gen.generate_titles(session) == [
        SuggestedStreamTitle(title="The guys save humanity in Pandemic")
    ]
    coop_bgg.resolve_game_details.assert_called_once_with(bgg_id=30549, game_name="Pandemic")
    coop_prompt = http.post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert "Play mode (from BoardGameGeek): Cooperative game" in coop_prompt
    assert "Categories: Medical" in coop_prompt
    assert "Mechanics: Cooperative Game, Hand Management" in coop_prompt
    assert (
        "Game summary (from BoardGameGeek): Save humanity from four outbreaks together."
        in coop_prompt
    )

    comp_bgg = MagicMock(spec=BggClient)
    comp_bgg.resolve_game_details.return_value = BggGameDetails(
        bgg_id=295947,
        name="Cascadia",
        categories=["Animals"],
        mechanics=["Tile Placement"],
        is_cooperative=False,
        description="Build the best Pacific Northwest habitat.",
    )
    gen_comp = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        bgg_client=comp_bgg,
        http_session=http,
    )
    gen_comp.generate_titles(_sample_session())
    comp_prompt = http.post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert "Play mode (from BoardGameGeek): Competitive game" in comp_prompt
    assert "Categories: Animals" in comp_prompt
    assert "Mechanics: Tile Placement" in comp_prompt

    failing_bgg = MagicMock(spec=BggClient)
    failing_bgg.resolve_game_details.side_effect = RuntimeError("bgg boom")
    gen_fail = StreamTitleGenerator(
        enabled_provider=lambda: True,
        gemini_api_key_provider=lambda: "gem-key",
        gemini_model_provider=lambda: "gemini-helium",
        bgg_client=failing_bgg,
        http_session=http,
    )
    assert len(gen_fail.generate_titles(_sample_session())) == 1
    fail_prompt = http.post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert "Play mode (from BoardGameGeek)" not in fail_prompt
