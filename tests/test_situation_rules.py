"""出来事(話し手が話したこと)への反応のテスト(`persona-appraisal-review.md`。Issue #42)。"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from mycompanion.channel.types import TurnInput
from mycompanion.config import EngineSettings
from mycompanion.emotion.models import Situation
from mycompanion.engine.engine import Engine, _expression_text
from mycompanion.engine.stores import InMemoryStores
from mycompanion.llm.mock import MockLLMClient
from mycompanion.persona import io as pio
from mycompanion.persona.lint import lint
from mycompanion.persona.simulate import persona_from_definition
from mycompanion.state import events as ev
from mycompanion.state.emotion_state import EmotionVector, Temperament, update_companion

OFF = EngineSettings(situation_rules_enabled=False)
ON = EngineSettings()  # 既定で有効
NO_ANGER = ON.model_copy(update={"situation_anger_in_distress": False})
SESSION = uuid.uuid4()
NOW = datetime(2026, 12, 20, 3, 0, tzinfo=UTC)
SAMPLES = ("sample_hitonatsukoi", "sample_oshaberi", "sample_kuchibeta", "sample_kamoku")
TEXTS = {
    "injustice": "同僚に手柄を横取りされた。", "loss": "ハムスターが昨日死んじゃった。", "setback": "試験に落ちちゃった。",
    "hardship": "最近ぜんぜん眠れないんだ。", "achievement": "資格試験に受かったよ。", "good_plan": "明日から旅行なんだ。",
    "kindness": "電車で席を譲ったよ。", "dishonesty": "友達に嘘をついて断った。",
}  # fmt: skip


def rule(kind: str, gain: float = 1.0, **effects: float) -> ev.EventRule:
    return ev.EventRule(id=f"r_{kind}", trigger=kind, gain=gain, effects=effects)


def told(kind: str, intensity: float = 0.8, confidence: float = 0.9, whose: str = "user") -> Situation:
    return Situation(kind=kind, confidence=confidence, intensity=intensity, whose=whose)


def ctx(*situations: Situation, **changes) -> ev.EventContext:
    base = ev.EventContext(
        speech_acts=[], target="other", relationship=0.0, companion={}, session_id=SESSION, turn_no=2,
        first_turn=False, days_since_last_session=None, today=date(2026, 12, 20), now=NOW,
        degraded=False, crisis=False, persona_request=False, distress=False, situations=list(situations),
    )  # fmt: skip
    return replace(base, **changes)


def run(rules, context, counters=None, total=None, reactivity=0.5, settings=ON) -> ev.EventOutcome:
    return ev.evaluate(rules, context, counters or {}, total or {}, reactivity, settings)


def test_enabled_by_default():
    assert ON.situation_rules_enabled and ON.situation_anger_in_distress


def test_disabled_leaves_no_trace():
    outcome = run([rule("loss", sadness=1.0)], ctx(told("loss")), settings=OFF)
    assert outcome == ev.EventOutcome()


def test_strength_depends_on_whose_story_it_is():
    grief = [rule("loss", sadness=1.0)]
    assert run(grief, ctx(told("loss"))).situation_categories == {"sadness": pytest.approx(0.4)}
    assert run(grief, ctx(told("loss", whose="distant"))).situation_categories == {"sadness": pytest.approx(0.2)}
    assert run(grief, ctx(told("loss", whose="fiction"))).hits == []
    assert run(grief, ctx(told("loss", confidence=0.59))).hits[0]["suppressed_by"] == "G5"


def test_caps_are_separate_from_speech_acts():
    grief = [rule("loss", sadness=1.0)]
    first = run(grief, ctx(told("loss", intensity=1.0)), reactivity=1.0, total={"sadness": 0.6})
    assert first.situation_categories == {"sadness": 0.5} and first.categories == {}  # 発話行為の累計は使わない
    assert first.session_total == {"sadness": 0.6, "situation:sadness": 0.5} and first.hits[0]["capped"] == {"sadness": 0.5}
    spent = run(grief, ctx(told("loss", intensity=1.0)), reactivity=1.0, total={"situation:sadness": 0.9})
    assert spent.situation_categories == {"sadness": pytest.approx(0.1)}
    weak = run([rule("dishonesty", disgust=1.0)], ctx(told("dishonesty", intensity=1.0)), reactivity=1.0)
    assert weak.situation_categories == {"disgust": 0.25}


def test_same_kind_decays():
    rules, counters, total, steps = [rule("injustice", anger=1.0)], {}, {}, []
    for turn in range(1, 6):
        outcome = run(rules, ctx(told("injustice"), turn_no=turn), counters, total)
        counters, total = {**counters, **outcome.counters}, outcome.session_total
        steps.append(outcome.situation_categories["anger"])
    assert steps == [0.4, 0.2, 0.1, 0.05, 0.025]


@pytest.mark.parametrize("changes, reason", [({"crisis": True}, "G2"), ({"degraded": True}, "G1"), ({"persona_request": True}, "G3")])
def test_guards_stop_situations(changes, reason):
    outcome = run([rule("loss", sadness=1.0)], ctx(told("loss"), **changes))
    assert outcome.situation_categories == {} and outcome.hits[0]["suppressed_by"] == reason


def test_distress_lets_only_sadness_and_worry_through():
    mixed = run([rule("injustice", anger=1.0, sadness=0.5)], ctx(told("injustice"), distress=True), settings=NO_ANGER)
    assert mixed.situation_categories == {"sadness": pytest.approx(0.2)}
    assert run([rule("injustice", disgust=1.0)], ctx(told("injustice"), distress=True), settings=NO_ANGER).hits[0]["suppressed_by"] == "G4"
    # つらい相手の失敗に、期待(次への興味)を見せない。うれしい報告への喜びは通す
    assert run([rule("setback", anticipation=1.0)], ctx(told("setback"), distress=True)).situation_categories == {}
    assert run([rule("achievement", joy=1.0)], ctx(told("achievement"), distress=True)).situation_categories


def test_anger_in_distress_is_only_for_injustice():
    rules = [rule("injustice", anger=1.0), rule("dishonesty", disgust=1.0)]
    outcome = run(rules, ctx(told("injustice"), told("dishonesty"), distress=True), settings=ON)
    assert set(outcome.situation_categories) == {"anger"}
    assert run(rules, ctx(told("injustice"), distress=True, crisis=True), settings=ON).situation_categories == {}


def test_unfit_directions_and_blame_toward_persona_are_stopped():
    assert run([rule("loss", joy=1.0)], ctx(told("loss"))).hits[0]["suppressed_by"] == "G6"
    assert run([rule("achievement", sadness=1.0)], ctx(told("achievement"))).hits[0]["suppressed_by"] == "G6"
    blamed = run([rule("injustice", anger=1.0)], ctx(told("injustice"), target="character"))
    assert blamed.situation_categories == {}  # 責められているのはペルソナ。「一緒に怒る」にしない


@pytest.mark.parametrize("sync, expected", [(0.0, 0.4), (0.25, 0.4), (0.75, 0.6)])
def test_sync_and_situation_take_the_larger(sync, expected):
    temper = Temperament.from_json({"reactivity": 0.5, "recovery_rate": 0.0})
    user = EmotionVector()
    user.categories["sadness"] = 0.8
    outcome = run([rule("loss", sadness=1.0)], ctx(told("loss")))
    updated = update_companion(EmotionVector(), temper, user, sync, [], outcome)
    assert updated.state.categories["sadness"] == pytest.approx(expected)


def test_lint_rejects_unfit_directions():
    raw = pio.load_raw(pio.persona_path("sample_kamoku"))
    raw["event_rules"] = [{"id": "x1", "trigger": {"kind": "situation", "name": "loss"}, "effects": {"joy": 0.5}, "gain": 0.3}]
    assert "E13" in {f.code for f in lint(raw).findings}


def test_seep_text_does_not_name_a_level():
    text = _expression_text({"emotion": "sadness", "level": 0.2, "stage": "seep", "cause": "X"})
    assert "わずかに" in text and "一言だけ" not in text


# --- サンプル4体(エンジンを通す)---


async def talk(persona_id: str, texts: list[str], settings: EngineSettings = ON) -> list[dict]:
    persona = persona_from_definition(pio.load(pio.persona_path(persona_id)))
    stores = InMemoryStores()
    stores.add_persona(persona)
    engine, user = Engine(MockLLMClient(), stores, settings), uuid.uuid4()
    return [
        (await engine.handle_turn(user, TurnInput(channel="cli", persona_id=persona_id, text=t), NOW)).state for t in texts
    ]


async def test_samples_react_differently_and_visibly():
    distinct = shown = 0
    for text in TEXTS.values():
        mains = []
        for persona_id in SAMPLES:
            (state,) = await talk(persona_id, [text])
            moved = state["companion"].get("situation_effects", {})
            mains.append(max(moved, key=moved.get) if moved else None)
            shown += "stage" in (state["plan"]["companion_expression"] or {})
        distinct += len(set(mains)) > 1
    assert distinct >= 6, distinct
    assert shown >= 0.6 * len(TEXTS) * len(SAMPLES), shown


@pytest.mark.parametrize("persona_id", SAMPLES)
async def test_emotions_do_not_pile_up_and_return(persona_id):
    rant = await talk(persona_id, [TEXTS["injustice"]] * 5)
    values = [max(s["companion"]["categories"].values()) for s in rant]
    assert max(values) <= 0.65 and values[-1] < max(values)
    calm = await talk(persona_id, [TEXTS["injustice"]] + ["そうなんだ。"] * 8)
    assert max(calm[-1]["companion"]["categories"].values()) < 0.25 * max(calm[0]["companion"]["categories"].values())


@pytest.mark.parametrize("persona_id", SAMPLES)
async def test_disabled_samples_do_not_react(persona_id):
    for text in TEXTS.values():
        (state,) = await talk(persona_id, [text], OFF)
        assert state["companion"]["situation_effects"] == {}
        assert "stage" not in (state["plan"]["companion_expression"] or {})
