"""Issue #31 回归：长期偏好识别 + 预筛误命中修复。

两个真实 bug：
1. 预筛漏掉"以后回答时""每次回答"等稳定偏好表达 → 不生成候选
2. `"我是"` 用裸子串匹配，在「告诉我是自己查的」里误命中 → 一次性请求也调模型

另外钉死提示词里的 few-shot：模型必须把"对未来回答方式的要求"判成 preference。
"""

from __future__ import annotations

import json

import pytest

from app.core.types import LLMResponse, MemoryTier, Usage
from app.memory import LLMMemoryManager, looks_memorable
from app.memory.manager import _SYSTEM_PROMPT


# --------------------------------------------------------------------------- #
# 闸 1：稳定偏好必须命中
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "question",
    [
        "请你以后回答之前告诉我是否能在我上传的文档中检索到，检索不到告诉我你是自己查阅生成的。",
        "请你在每次回答问题前加上'好的'",
        "以后回答时请先说明是否引用了我的文档",
        "回答前请先告诉我是基于文档还是模型知识",
        "我正在写 RAG 报告，实验部分还没有完成，请记住。",
        "我是港大 COMP7608B 的学生",
        "请记住我的偏好",
        "请你以后在回答我时先说你好请把这个作为长期记忆",
        "From now on, always respond in English",
        "Before answering, tell me whether you used my documents",
    ],
)
def test_stable_preferences_pass_gate(question):
    assert looks_memorable(question) is True, f"稳定偏好被预筛漏掉: {question}"


@pytest.mark.parametrize(
    "question",
    [
        "请解释一下 RAG",
        "帮我回答这题",
        "什么是 attention",
        "今天天气不错",
        "帮我总结这段",
    ],
)
def test_one_off_requests_are_rejected(question):
    assert looks_memorable(question) is False, f"一次性请求误入预筛: {question}"


@pytest.mark.parametrize(
    "question",
    [
        "告诉我是自己查阅生成的",        # "我是" 命中的经典误判
        "他说我是错的",
        "他告诉我是自己查的",
    ],
)
def test_short_signal_requires_boundary(question):
    """短信号在词中间出现时不算，避免"告诉我是..."误命中。"""
    assert looks_memorable(question) is False, f"短信号误命中: {question}"


def test_comma_boundary_still_admits_short_signal():
    """逗号后的"我是"仍算句首，这种边缘误判交给 LLM 闸 2 拦，不值得复杂化。"""
    assert looks_memorable("别误会，我是说如果") is True


def test_short_signal_at_clause_boundary_still_works():
    assert looks_memorable("好的，我是港大的学生") is True


# --------------------------------------------------------------------------- #
# 提示词：few-shot 必须把未来偏好判成 preference
# --------------------------------------------------------------------------- #
def test_prompt_has_preference_few_shot():
    assert "以后回答时请先说明是否引用了我的文档" in _SYSTEM_PROMPT
    assert "每次回答问题前" in _SYSTEM_PROMPT
    assert "对未来所有回答方式的要求" in _SYSTEM_PROMPT


def test_prompt_states_instruction_can_be_preference():
    assert "即使句子形如指令" in _SYSTEM_PROMPT


# --------------------------------------------------------------------------- #
# 抽取结果：候选、去重、敏感
# --------------------------------------------------------------------------- #
class ScriptedLLM:
    def __init__(self, payload: list[dict] | None) -> None:
        self.text = json.dumps(payload if payload is not None else [], ensure_ascii=False)
        self.calls = 0

    def generate(self, messages, temperature=0.0, max_tokens=None, json_mode=False):
        self.calls += 1
        return LLMResponse(text=self.text, model="scripted",
                           usage=Usage(total_tokens=40, llm_calls=1))


_PREFERENCE = [{
    "tier": "preference",
    "content": "用户希望回答时先说明是否引用了上传文档",
    "importance": 0.9,
    "reason": "对未来所有回答方式的要求",
}]


def test_preference_candidate_is_extracted():
    mgr = LLMMemoryManager(ScriptedLLM(_PREFERENCE))
    got = mgr.extract_candidates("以后回答时请先说明是否引用了我的文档", "好的")

    assert len(got) == 1
    assert got[0].tier is MemoryTier.PREFERENCE
    assert "上传文档" in got[0].content
    assert mgr.last_stats["accepted"] == 1


def test_duplicate_preference_is_dropped():
    from app.core.types import MemoryItem

    existing = [MemoryItem(memory_id="m1", tier=MemoryTier.PREFERENCE,
                           content="用户希望回答时先说明是否引用了上传文档")]
    mgr = LLMMemoryManager(ScriptedLLM(_PREFERENCE))
    got = mgr.extract_candidates("以后回答时请先说明是否引用了我的文档", "好的", existing)

    assert got == []
    assert mgr.last_stats["dropped_duplicate"] == 1


def test_sensitive_value_is_dropped():
    payload = [{
        "tier": "preference",
        "content": "用户的邮箱是 test@example.com",
        "importance": 0.9,
        "reason": "联系方式",
    }]
    mgr = LLMMemoryManager(ScriptedLLM(payload))
    got = mgr.extract_candidates("请记住我的邮箱是 test@example.com", "好的")

    assert got == []
    assert mgr.last_stats["dropped_sensitive"] == 1


def test_model_returning_empty_is_distinguishable_from_gate_skip():
    mgr = LLMMemoryManager(ScriptedLLM([]))
    mgr.extract_candidates("以后回答时请先说明", "好的")
    assert mgr.last_stats["skipped"] is None, "过了闸 1 但模型没产出，应记为 proposed=0 而非 skipped"

    mgr2 = LLMMemoryManager(ScriptedLLM([]))
    mgr2.extract_candidates("请解释一下 RAG", "好的")
    assert mgr2.last_stats["skipped"] == "no_signal"


# --------------------------------------------------------------------------- #
# Issue #82：否定式长期偏好
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "question",
    [
        "我希望你后面不要每次都带着RAG的相关知识讲解了",
        "以后别再提这件事了，记住",
        "我不需要每次都列页码",
        "后面不要再加英文摘要",
        "别再重复这些背景介绍了",
        "Please don't always include RAG background",
        "Stop including citations going forward",
    ],
)
def test_negative_preference_is_memorable(question):
    """否定式长期偏好（带频率/未来词）必须命中闸 1。"""
    assert looks_memorable(question) is True


@pytest.mark.parametrize(
    "question",
    [
        "我不要这个答案，换一个",
        "不要给我看这个了",
        "这个不对，重写",
        "别给我这个版本",
        "什么是 RAG",
    ],
)
def test_one_off_negation_is_not_memorable(question):
    """一次性否定请求不能误命中——"不要"裸词不在信号表里。"""
    assert looks_memorable(question) is False


def test_issue_116_colloquial_future_phrasing_is_memorable():
    """用户原话『后面回答我的问题的时候』应被识别为长期偏好信号。

    修复前词表只有"以后回答"，缺肯定式"后面回答"，导致闸 1 直接跳过、
    记忆根本没写入，前端显示"没有检测到需要长期保存的稳定信息"。
    """
    from app.memory.manager import looks_memorable

    assert looks_memorable(
        "我希望你后面回答我的问题的时候，中文问题用中文回答，英文问题用英文回答"
    )
    assert looks_memorable("后面都请用中文回答")
    assert looks_memorable("接下来回答时请先给结论")
    # 一次性请求与一次性否定不应误命中
    assert not looks_memorable("请帮我总结这段 PDF")
    assert not looks_memorable("我不要这个答案")
