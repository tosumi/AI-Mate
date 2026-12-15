"""呼び方の統一の前の名前で書かれた定義も、読み込める(persona-terminology.md)。"""

from pathlib import Path

import yaml

from mycompanion.persona.schema import PersonaDefinition

SAMPLE = Path("personas/sample_kamoku/persona.yaml")


def _old_style() -> dict:
    data = yaml.safe_load(SAMPLE.read_text(encoding="utf-8"))
    data["character_id"] = data.pop("persona_id")
    fixed = data.get("adaptation", {}).get("fixed")
    if fixed:
        data["adaptation"]["fixed"] = ["character_name" if f == "persona_name" else f for f in fixed]
    return data


def test_old_names_are_converted():
    new = PersonaDefinition.model_validate(yaml.safe_load(SAMPLE.read_text(encoding="utf-8")))
    old = PersonaDefinition.model_validate(_old_style())
    assert old == new
    assert "character_name" not in old.adaptation.fixed


def test_new_name_wins_when_both_are_given():
    data = _old_style()
    data["persona_id"] = "new_id"
    assert PersonaDefinition.model_validate(data).persona_id == "new_id"
