"""LINE での、ユーザーとペルソナの分離(本体仕様書 §13.4.6、§14、§15.1 の M12 の手順5)。

2人のユーザーが、2人のペルソナと、1つの Webhook に混ざって話しても、LLM に渡るものと LINE に送るものに、
ほかの組の言葉が入らないことを確かめる。行レベルセキュリティは `tests/live/test_line_inbox_live.py` で確かめる。
"""

from contextvars import ContextVar

from mycompanion.line import messages as msg
from tests.test_line_webhook import LINE_A, LINE_B, USER_B, Line
from tests.test_memory import USER_A

WORDS = {
    (USER_A, "char_1"): "アオサギ", (USER_A, "char_2"): "カワセミ",
    (USER_B, "char_1"): "ヤマネコ", (USER_B, "char_2"): "モモンガ",
}  # fmt: skip
ACCOUNTS = {USER_A: LINE_A, USER_B: LINE_B}
LLM_METHODS = ("estimate_emotion", "draft", "filter", "embed")


def leaked(owner, text: str) -> list[str]:
    return [word for pair, word in WORDS.items() if pair != owner and word in text]


async def test_users_and_personas_never_mix_on_line():
    line = Line()
    current: ContextVar[tuple | None] = ContextVar("current", default=None)
    seen: list[tuple[tuple, str, str]] = []  # (ユーザーとペルソナ, メソッド, LLM に渡したもの)
    tokens: dict[str, tuple] = {}

    async def handle(job, now):
        current.set((job.user_id, job.persona_id))
        return await line.processor.handle(job, now)

    def record(name: str):
        original = getattr(line.env.llm, name)

        async def call(*args, **kwargs):
            if (owner := current.get()) is not None:
                seen.append((owner, name, repr((args, kwargs))))
            return await original(*args, **kwargs)

        setattr(line.env.llm, name, call)

    line.queue._handler = handle
    for name in LLM_METHODS:
        record(name)
    for user, account in ACCOUNTS.items():
        await line.join(user, account)
    for (user, persona), word in WORDS.items():
        await line.env.add(f"ユーザーが飼いたい動物は{word}", user=user, persona_id=persona, importance=0.9)

    async def everyone_says(text: str) -> None:
        """全員が、相手を切り替えながら話す。1つの Webhook で届く。"""
        events = []
        for persona in ("char_1", "char_2"):
            for user, account in ACCOUNTS.items():
                events.append(line.event("postback", account, postback={"data": msg.PICK + persona}))
                say = line.say(text.format(word=WORDS[(user, persona)]), account)
                tokens[say["replyToken"]] = (user, persona)
                events.append(say)
        await line.deliver(*events)

    await everyone_says("飼いたい動物は{word}なんだ。覚えておいてね")
    await everyone_says("飼いたい動物の話、覚えてる?")
    for user, persona in WORDS:
        await line.env.engine.close_session(user, persona, now=line.now)  # 会話から、記憶を作る
    await everyone_says("飼いたい動物の話、覚えてる?")

    assert [(owner, name, found) for owner, name, text in seen if (found := leaked(owner, text))] == []
    for owner, word in WORDS.items():
        # 検査が空振りしていないこと: 自分の言葉は、記憶・履歴から、下書きに届いている
        drafts = [text for pair, name, text in seen if pair == owner and name == "draft"]
        assert len(drafts) == 3 and all(word in text for text in drafts)
        assert len(line.turns(*owner)) == 3 and not leaked(owner, "".join(line.turns(*owner)))
        memories = await line.env.mstore.list(*owner)
        assert len(memories) >= 2 and not leaked(owner, "".join(m.summary for m in memories))
    answered = [body for body in line.api.sent("reply") if body["replyToken"] in tokens]
    assert len(answered) == len(tokens) == 12
    for body in answered:
        user, persona = tokens[body["replyToken"]]
        assert {m["sender"]["name"] for m in body["messages"]} == {{"char_1": "ミナト", "char_2": "ソラ"}[persona]}
        assert not leaked((user, persona), repr(body))
