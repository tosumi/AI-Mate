"""話し手が話した出来事の読み取りのテスト(`persona-appraisal-review.md` §3.1、§3.2)。"""

import json
from collections import Counter
from pathlib import Path
from typing import get_args

import pytest

from mycompanion.config import AzureOpenAIConfig, EngineSettings
from mycompanion.emotion.models import (
    EmotionEstimate,
    EstimationResult,
    Situation,
    SituationKind,
    SituationWhose,
)
from mycompanion.eval import emotion_eval
from mycompanion.llm.azure_openai import AzureOpenAILLMClient, _first_json
from mycompanion.llm.client import EmotionContext
from mycompanion.llm.prompts.emotion import OUTPUT_SCHEMA, SYSTEM_PROMPT

DATASET = Path(emotion_eval.__file__).parent / "data" / "situations_ja_v0.jsonl"


def test_vocabulary_matches_schema_and_prompt():
    item = OUTPUT_SCHEMA["properties"]["situations"]["items"]["properties"]
    assert item["kind"]["enum"] == list(get_args(SituationKind))
    assert item["whose"]["enum"] == list(get_args(SituationWhose))
    assert all(f"{kind}=" in SYSTEM_PROMPT for kind in get_args(SituationKind))


def test_dataset_is_balanced_and_not_in_the_prompt():
    cases = emotion_eval.load_cases(DATASET)
    counts = Counter(case.tags[0] for case in cases)
    assert counts.pop("none") == 24 and counts == dict.fromkeys(get_args(SituationKind), 6)
    assert not any(case.text in SYSTEM_PROMPT for case in cases)  # 評価の例文を、指示に書かない


@pytest.mark.parametrize(
    ("situations", "found"),
    [
        ([("loss", 0.9, "user")], True),
        ([("loss", 0.9, "distant")], True),
        ([("loss", 0.5, "user")], False),
        ([("loss", 0.9, "fiction")], False),
        ([], False),
    ],
)
def test_check_counts_only_confident_real_events(situations, found):
    estimate = EmotionEstimate(
        situations=[Situation(kind=k, confidence=c, intensity=0.5, whose=w) for k, c, w in situations]
    )
    result = EstimationResult(estimate=estimate)
    assert emotion_eval.check(result, {"situations_any": ["loss"]}) == {"situation": found}
    assert emotion_eval.check(result, {"no_situation": True}) == {"no_situation": not found}


async def test_client_keeps_two_distinct_situations():
    raw = EmotionEstimate().model_dump(mode="json") | {"rule_matches": []}
    raw["situations"] = [
        {"kind": kind, "confidence": c, "intensity": 0.5, "whose": "user"}
        for kind, c in [("loss", 0.4), ("setback", 0.7), ("loss", 0.9), ("hardship", 0.6)]
    ]

    class Response:
        output_text = json.dumps(raw)
        status = "completed"
        output = ()
        usage = None
        incomplete_details = None

    class Responses:
        async def create(self, **_):
            return Response()

    class Client:
        responses = Responses()

    client = AzureOpenAILLMClient(
        AzureOpenAIConfig("https://x.example.invalid/", {"emotion": "e"}), EngineSettings(), client=Client()
    )
    result = await client.estimate_emotion("x", EmotionContext())
    assert [(s.kind, s.confidence) for s in result.estimate.situations] == [("loss", 0.9), ("setback", 0.7)]


def test_repeated_json_uses_the_first_one():
    # gpt-6-luna が、完全な JSON を2回続けて出すことがある
    assert _first_json('{"a": 1}') == {"a": 1}
    assert _first_json('{"a": 1}{"a": 2}') == _first_json('{"a": 1}\n{"a": 2}\n') == {"a": 1}


@pytest.mark.parametrize("junk", [" flirt?", " xx\n", " \nzz} \n<style> \nNo trailing."])
def test_repeated_json_with_junk_between_is_read(junk):
    # gpt-6-luna の実際の出力の形(付録F.7)。間にごみが入っても、同じ項目の JSON が続くなら、1つ目を使う
    assert _first_json('{"a": 1, "b": {"c": 2}}' + junk + '{"a": 1, "b": {"c": 2}}') == {"a": 1, "b": {"c": 2}}
    with pytest.raises(json.JSONDecodeError):
        _first_json('{"a": 1, "b": {"c": 2}}' + junk + '{"c": 2}')


@pytest.mark.parametrize("text", ["", '{"a": 1', '{"a": 1}{"a":', '{"a": 1} 補足です'])
def test_broken_json_is_still_an_error(text):
    with pytest.raises(json.JSONDecodeError):
        _first_json(text)


def test_situations_come_last():
    # speech_acts の近くに置くと、第三者への愚痴を、相手への敵意と取り違えやすくなる(付録F.6)
    assert list(OUTPUT_SCHEMA["properties"])[-1] == OUTPUT_SCHEMA["required"][-1] == "situations"
    assert SYSTEM_PROMPT.index("- situations:") > SYSTEM_PROMPT.index("- rule_matches:")
