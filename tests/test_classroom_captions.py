from types import SimpleNamespace

import pytest

from classroom.captions import ClassroomCaptions
from whisperlivekit.timed_objects import ASRToken, FrontData, Segment, State
from whisperlivekit.tokens_alignment import TokensAlignment


def test_math_glossary_preserves_bounds_and_falls_back_when_marker_is_lost():
    class Model(ClassroomCaptions):
        def __init__(self):
            self.seen = []

        def decode(self, texts):
            self.seen.extend(texts)
            return {
                "Zero [7001] does not imply [7002].": ["零[7001]不代表[7002]。"],
                "A [7001] is useful.": ["没有标记。"],
                "A random variable is useful.": ["随机变量很有用。"],
            }[texts[0]]

    model = Model()
    assert model.translate(["Zero covariance does not imply independence."], "probability") == ["零协方差不代表独立性。"]
    assert model.translate(["A random variable is useful."], "probability") == ["随机变量很有用。"]
    assert model.seen[-1] == "A random variable is useful."


def test_spoken_inequality_keeps_its_direction_and_boundary():
    class Model(ClassroomCaptions):
        def __init__(self):
            pass

        def translate_clauses(self, texts, course):
            return [{"the modulus is always": "模总是", "x is": "x", "and y is": "且 y"}[t] for t in texts]

    model = Model()
    assert model.translate(["the modulus is always less equal than 1."], "probability") == ["模总是≤ 1."]
    assert model.translate(["x is less than or equal to zero and y is greater or equal to -2.5."],
                           "probability") == ["x≤ 0且 y≥ -2.5."]


def test_long_causal_sentence_preserves_both_clauses():
    class Model(ClassroomCaptions):
        def __init__(self):
            pass

        def decode(self, texts):
            assert texts == ["The instrument kept recording after the classroom emptied",
                             "due to the delayed shutdown signal."]
            return ["教室清空后仪器还在记录。", "因为关机信号有延迟。"]

    source = "The instrument kept recording after the classroom emptied due to the delayed shutdown signal."
    assert Model().translate([source], "general") == ["教室清空后仪器还在记录，因为关机信号有延迟。"]


def test_coordinated_method_keeps_its_fold_count():
    class Model(ClassroomCaptions):
        def __init__(self):
            pass

        def decode(self, texts):
            assert texts == ["We partitioned the entire collection into subsets"]
            return ["我们将整个数据集划分为子集。"]

    text = "We partitioned the entire collection into subsets and apply five-fold cross-validation."
    assert Model().translate([text], "general") == ["我们将整个数据集划分为子集，采用五折交叉验证。"]


@pytest.mark.asyncio
async def test_revised_english_is_retranslated_and_closed_lines_are_reused():
    class Model(ClassroomCaptions):
        def __init__(self):
            self.calls = []

        def translate(self, texts, course):
            self.calls.extend(texts)
            return ["译 " + t for t in texts]

    def line(text, start, end):
        return Segment(start, end, text, speaker=1)

    async def updates():
        yield FrontData(lines=[line("Two", 0, 1)])
        yield FrontData(lines=[line("Two events.", 0, 2)])
        yield FrontData(lines=[line("Two events.", 0, 2), line("At most.", 3, 4)])

    model = Model()
    results = [item async for item in model.stream(updates(), "general")]
    assert model.calls == ["Two", "Two events.", "At most."]
    assert [(r.text, r.translation, r.end) for r in results[-1].lines] == [
        ("Two events.", "译 Two events.", 2), ("At most.", "译 At most.", 4)]


@pytest.mark.parametrize("classroom,expected", [(False, [" One. Two"]), (True, [" One.", " Two"])])
def test_classroom_sentence_boundaries_leave_original_server_behavior_intact(classroom, expected):
    state = State(new_tokens=[ASRToken(0, 1, " One."), ASRToken(1, 2, " Two")])
    alignment = TokensAlignment(state, SimpleNamespace(diarization=False, caption_phrases=classroom), "")
    alignment.update()
    rows, _, _ = alignment.get_lines(audio_time=2)
    assert [line.text for line in rows] == expected
