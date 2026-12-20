"""ペルソナの立場の指示(聞き役になりすぎないこと)のテスト(本体仕様書 §8.1、§8.2)。"""

from pathlib import Path

import pytest

from mycompanion.engine import planner
from mycompanion.engine.engine import TASTE_LIMIT, _tastes
from mycompanion.llm.client import Persona
from mycompanion.llm.prompts import draft
from mycompanion.persona import io as pio


def _block(crisis: bool = False, **extra):
    return draft.directive_block(
        strategy="s", tone="t", length="l", avoid=[], ask_clarify=False, user_state="", companion_expression="",
        crisis=crisis, **extra,
    )  # fmt: skip


def test_stance_and_tastes_are_given():
    text = _block(likes=["ねこ"], dislikes=["虫"])
    assert "あなたは支援者や相談員ではありません" in text
    assert "- 好き: ねこ" in text and "- 苦手: 虫" in text
    assert "感想・意見・好みは" in text


def test_crisis_has_no_stance():
    # 危機の場面では、立場や好き嫌いを入れず、安全の案内を優先する
    text = _block(crisis=True, likes=["ねこ"], dislikes=["虫"])
    assert "支援者や相談員" not in text and "ねこ" not in text and "虫" not in text
    assert "加えない。" in text and "安全のための案内を必ず残す" in text


def test_gentle_tone_differs_only_in_crisis():
    assert "寄り添う" in planner.tone_text("gentle", crisis=True)
    assert "寄り添う" not in planner.tone_text("gentle")
    assert planner.tone_text("calm", crisis=True) == planner.tone_text("calm")


def test_tastes_are_strong_ones_in_order():
    items = [{"topic": "弱", "affinity": 0.1}, {"topic": "中", "affinity": 0.5}, {"topic": "強", "affinity": 0.9},
             {"topic": "苦", "affinity": -0.7}]  # fmt: skip
    persona = Persona("p", "名前", preferences=items)
    assert _tastes(persona, 1) == ["強", "中"] and _tastes(persona, -1) == ["苦"]
    many = Persona("p", "名前", preferences=[{"topic": str(i), "affinity": 0.5} for i in range(20)])
    assert len(_tastes(many, 1)) == TASTE_LIMIT


@pytest.mark.parametrize("persona_id", ["sample_hitonatsukoi", "sample_kamoku", "sample_kuchibeta", "sample_oshaberi"])
def test_samples_define_first_person(persona_id):
    style = pio.load(pio.persona_path(persona_id, Path("personas"))).speech_style
    assert "一人称は" in style or "自分のことを" in style
