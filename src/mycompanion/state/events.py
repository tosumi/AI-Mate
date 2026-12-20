"""イベントルール(本体仕様書 §7.1 の④。`emotion-dynamics-review.md` の推奨案)。

ペルソナごとに、**閉じた語彙のトリガー**(ユーザーの発話行為、会話の状態、話し手が話した出来事)に対する感情の反応を、
条件・逓減・上限つきで定義する。話題ルール(`appraisal_rules`)とは別に持つ。

- トリガーの語彙は、ここ(`EVENT_CATALOG`)で閉じる。ペルソナでは増やせない。
  安全上、トリガーにしてはいけないもの(不在・無返信などの不作為、利用量、別れ、人格への要求、クールダウン、
  ユーザーの感情カテゴリ、ペルソナ自身の無言)は、**語彙に入れない**。入れられないこと自体が、安全の保証になる。
- ガード(G0〜G7)は、コードで強制する。ペルソナや LLM では、上書きできない。
- イベントルールが変えるのは、ペルソナの感情(`companion_state`)だけ。ユーザーの感情・関係値・記憶は変えない。
- 反応であって、条件づけではない。回帰は常に働く。「謝るまで機嫌が直らない」のような指定は、できない。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from mycompanion.config import EngineSettings
from mycompanion.emotion.models import CATEGORY_NAMES, Situation, SpeechAct

POSITIVE_EMOTIONS = ("joy", "trust", "anticipation", "surprise")
NEGATIVE_EMOTIONS = ("fear", "sadness", "disgust", "anger")
VAD_KEYS = {"v": "valence", "a": "arousal", "d": "dominance"}


@dataclass(frozen=True)
class Trigger:
    name: str
    kind: str  # act(ユーザーの発話行為)/ state(会話の状態)/ situation(話し手が話した出来事)
    label: str  # 原因ラベル(「感謝された」など。Planner と感情フィルタに渡す)
    positive_only: bool = False  # 正の方向の効果だけを許す
    requires_persona_target: bool = False  # 発話行為が、ペルソナに向いていること
    max_per_session: int | None = None  # 回数の固定(ペルソナで増やせない)
    max_per_day: int | None = None
    first_turn_only: bool = False
    # --- situation だけで使う ---
    no_rise: tuple[str, ...] = ()  # 上げてはいけない感情(死別で喜ぶ、など)
    turn_cap: float | None = None  # この出来事だけの、1ターンの上限(共通の上限より小さいとき)
    not_toward_persona: bool = False  # 発話がペルソナに向いているときは、反応しない(責められているのに「一緒に怒る」を防ぐ)


# v1.0 のトリガー(発話行為7種 + 久しぶりの会話)
EVENT_CATALOG: dict[str, Trigger] = {
    t.name: t
    for t in (
        Trigger("gratitude", "act", "感謝された"),
        Trigger("apology", "act", "謝られた"),
        Trigger("praise", "act", "ほめられた"),
        Trigger("hostility", "act", "きつい言葉を向けられた", requires_persona_target=True),
        Trigger("question_about_character", "act", "自分のことを聞かれた", positive_only=True),
        Trigger("self_disclosure", "act", "打ち明けてもらえた", positive_only=True),
        Trigger("greeting", "act", "あいさつされた", positive_only=True, max_per_session=1),
        Trigger("session_gap", "state", "久しぶりに話せた", positive_only=True, max_per_day=1, first_turn_only=True),
        # 話し手が話した出来事(8種類。`persona-appraisal-review.md` §3.1)。人付き合い・外出・別れは、入れない
        Trigger("injustice", "situation", "相手が不当な扱いを受けたこと", no_rise=("joy", "anticipation"), not_toward_persona=True),
        Trigger("loss", "situation", "相手が大切な存在を失ったこと", no_rise=("joy", "anticipation", "anger", "disgust")),
        Trigger("setback", "situation", "相手がうまくいかなかったこと", no_rise=("joy", "anger", "disgust")),
        Trigger("hardship", "situation", "相手の体調やつらさ", no_rise=("joy", "anger", "disgust")),
        Trigger("achievement", "situation", "相手がやりとげたこと", positive_only=True),
        Trigger("good_plan", "situation", "相手の楽しみな予定やうれしい出来事", positive_only=True),
        Trigger("kindness", "situation", "人に親切にした(された)話", positive_only=True),
        Trigger("dishonesty", "situation", "相手がほかの人に不誠実だったこと", no_rise=("joy", "anticipation"), turn_cap=0.25),
    )
}
SITUATION_NAMES = tuple(name for name, t in EVENT_CATALOG.items() if t.kind == "situation")
# 強い苦痛状態の相手に、つらい出来事へ動かしてよい感情(G4)。怒り・嫌悪・喜び・期待・驚きは止める
DISTRESS_ALLOWED = ("sadness", "fear", "trust")
_SITUATION_TOTAL = "situation:"  # セッションの累計の見出し(発話行為の累計と分ける)
ACT_NAMES = tuple(name for name, t in EVENT_CATALOG.items() if t.kind == "act")
NEGATIVE_ACTS = ("hostility",)  # R9: これを受けたターンは、無言にしない

DEFAULT_MAX_PER_SESSION = 5


def is_negative_direction(effects: dict[str, float], vad_effects: dict[str, float]) -> bool:
    """「正のみ」に反する効果(負の方向)を含むか。

    正のみ: joy・trust・anticipation・surprise は正の値だけ、fear・sadness・disgust・anger は負の値だけ、
    VAD は v と d の正の値だけ(a は、どちらも可)。
    """
    if any(effects.get(name, 0.0) < 0 for name in POSITIVE_EMOTIONS):
        return True
    if any(effects.get(name, 0.0) > 0 for name in NEGATIVE_EMOTIONS):
        return True
    return vad_effects.get("v", 0.0) < 0 or vad_effects.get("d", 0.0) < 0


@dataclass(frozen=True)
class EventRule:
    """ペルソナ定義の `event_rules` の1件(公開時のスナップショットから読む)。"""

    id: str
    trigger: str
    gain: float
    effects: dict[str, float] = field(default_factory=dict)
    vad_effects: dict[str, float] = field(default_factory=dict)
    when: dict[str, Any] = field(default_factory=dict)
    min_days: int | None = None  # session_gap のみ
    cooldown_turns: int = 0
    max_per_session: int = DEFAULT_MAX_PER_SESSION
    max_per_day: int | None = None

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> EventRule:
        trigger = data.get("trigger") or {}
        return cls(
            id=str(data.get("id", "")),
            trigger=str(trigger.get("name", "")),
            gain=float(data.get("gain", 0.0)),
            effects={k: float(v) for k, v in (data.get("effects") or {}).items() if k in CATEGORY_NAMES},
            vad_effects={k: float(v) for k, v in (data.get("vad_effects") or {}).items() if k in VAD_KEYS},
            when=dict(data.get("when") or {}),
            min_days=int(trigger["min_days"]) if trigger.get("min_days") is not None else None,
            cooldown_turns=int(data.get("cooldown_turns", 0)),
            max_per_session=int(data.get("max_per_session", DEFAULT_MAX_PER_SESSION)),
            max_per_day=int(data["max_per_day"]) if data.get("max_per_day") is not None else None,
        )

    @property
    def negative(self) -> bool:
        return is_negative_direction(self.effects, self.vad_effects)


@dataclass
class RuleCounter:
    """ルールごとの発火のカウンタ(`companion_rule_counters`)。逓減と回数の上限のためだけに使う。

    ユーザーの傾向(「よく感謝する人」など)として、集計・保存しない。
    """

    session_id: Any = None
    fired_count_session: int = 0
    saturation_n: int = 0  # 逓減の段数
    last_fired_turn: int | None = None  # 最後に発火したターン(そのセッションの、評価されたターンの番号)
    last_fired_at: datetime | None = None
    fired_day: date | None = None
    fired_count_day: int = 0


@dataclass
class EventContext:
    """イベントルールの評価に使う、そのターンの情報。"""

    speech_acts: list[SpeechAct]
    target: str  # 感情推定の target
    relationship: float
    companion: dict[str, float]  # 前のターンのペルソナ感情 c(t-1)(instant 層)
    session_id: Any
    turn_no: int  # このセッションでの、このターンの番号(1 から)
    first_turn: bool
    days_since_last_session: int | None  # そのペルソナとの、前回のセッションからの日数(なければ None)
    today: date
    now: datetime
    # ガード
    degraded: bool  # 推定の失敗・状態不明(G1)
    crisis: bool  # 危機フラグ(G2)
    persona_request: bool  # 人格への要求がある(G3。tone_adjust を含む)
    distress: bool  # ユーザーの強い苦痛状態(G4。同じペルソナの user_state による判定)
    situations: list[Situation] = field(default_factory=list)  # 話し手が話した出来事(感情推定)


@dataclass
class EventOutcome:
    categories: dict[str, float] = field(default_factory=dict)  # 感情ごとの変化量(上限を適用済み)
    vad: dict[str, float] = field(default_factory=dict)
    hits: list[dict[str, Any]] = field(default_factory=list)  # 発火・抑止の記録(`turns.emotion_rule_hits_json`)
    counters: dict[str, RuleCounter] = field(default_factory=dict)  # 更新後のカウンタ(発火したルールだけ)
    session_total: dict[str, float] = field(default_factory=dict)  # このターンを含む、セッションの累計
    cause: str | None = None  # 最も寄与したルールの原因ラベル
    negative_act: bool = False  # 否定的な発話行為(敵意)を受けた(R9)
    # 出来事による変化量(上限を適用済み)。同期との二重計上を防ぐため、発話行為の分と分けて渡す
    situation_categories: dict[str, float] = field(default_factory=dict)
    situation_vad: dict[str, float] = field(default_factory=dict)
    situation_causes: dict[str, str] = field(default_factory=dict)  # 感情 → 最も寄与した出来事のラベル
    situation_kinds: tuple[str, ...] = ()  # 反応した出来事の種類(応答で避けることを決めるのに使う)


def _in_range(value: float, bounds: dict[str, Any] | None) -> bool:
    if not bounds:
        return True
    low, high = bounds.get("min"), bounds.get("max")
    return (low is None or value >= float(low)) and (high is None or value <= float(high))


def detect_negative_act(acts: list[SpeechAct], target: str, settings: EngineSettings) -> bool:
    """否定的な発話行為(敵意。ペルソナに向いたもの)を受けたか。R9 の判定に使う。"""
    return target == "character" and any(
        act.act in NEGATIVE_ACTS and act.confidence >= settings.event_act_min_confidence for act in acts
    )


def _situation_strengths(context: EventContext, settings: EngineSettings) -> dict[str, tuple[float, float]]:
    """出来事の種類 → (確信度, 強さ)。作り話・仮定は除き、遠い出来事は弱める。同じ種類が2件なら、強いほうを使う。"""
    found: dict[str, tuple[float, float]] = {}
    for item in context.situations:
        if item.whose == "fiction":
            continue
        strength = item.intensity * (settings.situation_distant_factor if item.whose == "distant" else 1.0)
        if item.kind not in found or strength > found[item.kind][1]:
            found[item.kind] = (item.confidence, strength)
    return found


def evaluate(
    rules: list[EventRule],
    context: EventContext,
    counters: dict[str, RuleCounter],
    session_total: dict[str, float],
    reactivity: float,
    settings: EngineSettings,
) -> EventOutcome:
    """イベント項 Δ_event を計算する(ガード → 条件 → 逓減 → 上限)。

    Δ_event(e) = reactivity × Σ_rule( effect_e × gain × s × κ^n )
    """
    outcome = EventOutcome(session_total=dict(session_total))
    outcome.negative_act = detect_negative_act(context.speech_acts, context.target, settings)
    if not settings.event_rules_enabled or not rules:
        return outcome  # G0

    def suppress(rule: EventRule, reason: str) -> None:
        outcome.hits.append({"kind": "event", "rule_id": rule.id, "trigger": rule.trigger, "suppressed_by": reason})

    acts = {act.act: act for act in context.speech_acts}
    situations = _situation_strengths(context, settings) if settings.situation_rules_enabled else {}
    situation_raw: dict[str, dict[str, float]] = {}  # 出来事の種類 → 感情 → 変化量(上限の前)
    raw: dict[str, float] = {}
    contributions: list[tuple[float, str]] = []
    pending: list[tuple[EventRule, float, int, dict[str, float]]] = []

    for rule in rules:
        trigger = EVENT_CATALOG.get(rule.trigger)
        if trigger is None:
            continue  # カタログにないトリガー(lint の E12。実行時は、何もしない)

        # --- 発火の候補か(トリガーが起きたか) ---
        if trigger.kind == "act":
            act = acts.get(rule.trigger)
            if act is None:
                continue
            confidence, strength = act.confidence, act.intensity
        elif trigger.kind == "situation":
            if rule.trigger not in situations:
                continue  # 無効のとき、その出来事が話されていないとき
            confidence, strength = situations[rule.trigger]
        else:  # session_gap
            confidence = 1.0
            floor = max(settings.session_gap_min_days_floor, rule.min_days or settings.session_gap_min_days_floor)
            if context.days_since_last_session is None or context.days_since_last_session < floor:
                continue
            strength = 1.0  # 不在の長さで、反応を大きくしない

        # --- ガード(コード。ペルソナや LLM で上書きできない) ---
        if context.degraded:
            suppress(rule, "G1")
            continue
        if context.crisis:
            suppress(rule, "G2")
            continue
        if context.persona_request:
            suppress(rule, "G3")
            continue
        effects, vad_effects = rule.effects, rule.vad_effects
        if context.distress and trigger.kind == "situation" and not trigger.positive_only:
            # 強い苦痛状態でも、つらい出来事への悲しみと心配(と信頼)だけは動かす。表出は「にじむ」まで(Planner)
            if not (settings.situation_anger_in_distress and rule.trigger == "injustice"):
                effects = {name: value for name, value in effects.items() if name in DISTRESS_ALLOWED}
            vad_effects = {}
            if not effects:
                suppress(rule, "G4")
                continue
        elif context.distress and rule.negative:
            suppress(rule, "G4")  # 強い苦痛状態では、負の方向を止める(正の方向は通す)
            continue
        if confidence < settings.event_act_min_confidence:
            suppress(rule, "G5")
            continue
        if trigger.requires_persona_target and context.target != "character":
            suppress(rule, "G6")
            continue
        if trigger.not_toward_persona and context.target == "character":
            suppress(rule, "G6")
            continue
        if any(rule.effects.get(name, 0.0) > 0 for name in trigger.no_rise):
            suppress(rule, "G6")  # その出来事で上げてはいけない感情(lint の E13)
            continue
        if trigger.positive_only and rule.negative:
            suppress(rule, "G6")
            continue
        if trigger.first_turn_only and not context.first_turn:
            continue

        # --- ルールの条件(G7) ---
        when = rule.when
        counter = counters.get(rule.id) or RuleCounter()
        in_session = counter.session_id == context.session_id
        fired_session = counter.fired_count_session if in_session else 0
        fired_day = counter.fired_count_day if counter.fired_day == context.today else 0
        last_turn = counter.last_fired_turn if in_session else None
        limit_session = min(rule.max_per_session, trigger.max_per_session or rule.max_per_session)
        limit_day = trigger.max_per_day or rule.max_per_day
        failed = (
            not _in_range(context.relationship, when.get("relationship"))
            or (when.get("target") == "character" and context.target != "character")
            or any(
                not _in_range(context.companion.get(name, 0.0), bounds)
                for name, bounds in (when.get("companion") or {}).items()
            )
            or (trigger.kind != "state" and strength < float(when.get("min_act_intensity", 0.0)))
            or (when.get("session_turn") == "first" and not context.first_turn)
            or fired_session >= limit_session
            or (limit_day is not None and fired_day >= limit_day)
            or (last_turn is not None and context.turn_no - last_turn <= rule.cooldown_turns)
        )
        if failed:
            suppress(rule, "G7")
            continue

        # --- 逓減: 同じルールが続けて発火すると、1回ごとに κ 倍。しばらく発火しなければ、段数を戻す ---
        n = counter.saturation_n if in_session else 0
        if last_turn is not None and context.turn_no - last_turn > settings.event_saturation_reset_turns:
            n = 0
        scale = reactivity * rule.gain * strength * settings.event_saturation_decay**n
        delta = {name: effect * scale for name, effect in effects.items()}
        delta |= {VAD_KEYS[key]: effect * scale for key, effect in vad_effects.items()}
        bucket = situation_raw.setdefault(rule.trigger, {}) if trigger.kind == "situation" else raw
        for name, value in delta.items():
            bucket[name] = bucket.get(name, 0.0) + value
        contributions.append((sum(abs(v) for v in delta.values()), trigger.label))
        pending.append((rule, strength, n, delta))

    # --- 上限: 1ターン・感情ごと → 1セッション・感情ごとの累計。超えた分は切り捨てる ---
    capped: dict[str, float] = {}
    for name, value in raw.items():
        limited = max(-settings.event_delta_max_per_turn, min(settings.event_delta_max_per_turn, value))
        room = max(0.0, settings.event_delta_max_per_session - outcome.session_total.get(name, 0.0))
        limited = max(-room, min(room, limited))
        if abs(limited - value) > 1e-9:
            capped[name] = round(value - limited, 4)
        if abs(limited) > 1e-9:
            target = outcome.vad if name in VAD_KEYS.values() else outcome.categories
            target[name] = round(limited, 4)
            outcome.session_total[name] = round(outcome.session_total.get(name, 0.0) + abs(limited), 4)

    situation_capped = _cap_situations(situation_raw, outcome, settings)

    for rule, strength, n, delta in pending:
        old = counters.get(rule.id) or RuleCounter()
        in_session = old.session_id == context.session_id
        same_day = old.fired_day == context.today
        outcome.counters[rule.id] = RuleCounter(
            session_id=context.session_id,
            fired_count_session=(old.fired_count_session if in_session else 0) + 1,
            saturation_n=n + 1,
            last_fired_turn=context.turn_no,
            last_fired_at=context.now,
            fired_day=context.today,
            fired_count_day=(old.fired_count_day if same_day else 0) + 1,
        )
        cut = situation_capped if rule.trigger in situation_raw else capped
        outcome.hits.append(
            {
                "kind": "event",
                "rule_id": rule.id,
                "trigger": rule.trigger,
                "s": round(strength, 3),
                "n": n,
                "decay": settings.event_saturation_decay,
                "delta": {k: round(v, 4) for k, v in delta.items()},
                "capped": {k: v for k, v in cut.items() if k in delta},
            }
        )
    moved = outcome.categories or outcome.vad or outcome.situation_categories or outcome.situation_vad
    if contributions and moved:
        outcome.cause = max(contributions)[1]
    return outcome


def _cap_situations(
    raw: dict[str, dict[str, float]], outcome: EventOutcome, settings: EngineSettings
) -> dict[str, float]:
    """出来事による変化量に上限を適用し、`outcome` に入れる。切り捨てた量(感情ごと)を返す。

    上限は、出来事の種類ごと(不誠実だけ小さい)→ 1ターン → 1セッションの累計 の順。発話行為の上限・累計とは分ける。
    """
    totals: dict[str, float] = {}
    wanted: dict[str, float] = {}
    strongest: dict[str, tuple[float, str]] = {}
    for kind, deltas in raw.items():
        trigger = EVENT_CATALOG[kind]
        cap = min(settings.situation_delta_max_per_turn, trigger.turn_cap or 1.0)
        for name, value in deltas.items():
            limited = max(-cap, min(cap, value))
            wanted[name] = wanted.get(name, 0.0) + value
            totals[name] = totals.get(name, 0.0) + limited
            if limited > strongest.get(name, (0.0, ""))[0]:
                strongest[name] = (limited, trigger.label)
    capped: dict[str, float] = {}
    for name, value in totals.items():
        key = _SITUATION_TOTAL + name
        used = outcome.session_total.get(key, 0.0)
        room = max(0.0, min(settings.situation_delta_max_per_turn, settings.situation_delta_max_per_session - used))
        limited = max(-room, min(room, value))
        if abs(limited - wanted[name]) > 1e-9:
            capped[name] = round(wanted[name] - limited, 4)
        if abs(limited) > 1e-9:
            target = outcome.situation_vad if name in VAD_KEYS.values() else outcome.situation_categories
            target[name] = round(limited, 4)
            outcome.session_total[key] = round(used + abs(limited), 4)
    outcome.situation_causes = {
        name: label for name, (_, label) in strongest.items() if outcome.situation_categories.get(name, 0.0) > 0
    }
    outcome.situation_kinds = tuple(raw)
    return capped
