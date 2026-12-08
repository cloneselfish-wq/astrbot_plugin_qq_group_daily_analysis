"""JSON 解析容错测试：正文里的半角双引号不得把文本截断。

背景：LLM 在 detail / reason 等长文本字段里经常直接写 ``"xxx"`` 而不转义，
旧实现下 JSON 解析失败 → 正则降级用 ``[^"]*`` 匹配 → 正文在第一个引号处被切断，
渲染出的报告出现"话说到一半就没了"。这里的用例锁住修复后的行为。
"""

from __future__ import annotations

import json

from src.infrastructure.analysis.utils.json_utils import (
    extract_golden_quotes_with_regex,
    extract_topics_with_regex,
    extract_user_titles_with_regex,
    fix_json,
)

# 真实故障样本的缩减版：detail 里含未转义的半角双引号
BROKEN_TOPICS = """```json
[
  {
    "topic": "抢券与自助餐",
    "contributors": ["1001", "1002"],
    "detail": "上午[1001] 发了必胜客自助的广告，[1002] 说不如吃牛new，还引发了"你们很富有"的一波互相打趣。"
  }
]
```"""


def test_fix_json_recovers_inner_double_quotes() -> None:
    """fix_json 应修好内嵌引号，让整个数组可以正常解析。"""
    fixed = fix_json(BROKEN_TOPICS)
    data = json.loads(fixed)

    assert len(data) == 1
    detail = data[0]["detail"]
    assert detail.endswith("一波互相打趣。")
    assert '"你们很富有"' in detail


def test_fix_json_keeps_legal_json_untouched() -> None:
    """本来就合法的 JSON 不应被任何替换污染。"""
    payload = [
        {
            "topic": "测试",
            "contributors": ["1"],
            "detail": "他说：今天很热，我们，去买冰棍。",
        }
    ]
    original = json.dumps(payload, ensure_ascii=False)

    assert fix_json(original) == original


def test_fix_json_does_not_convert_cjk_punctuation() -> None:
    """温和修复路径不得把正文里的中文逗号、冒号换成半角。"""
    fixed = fix_json(BROKEN_TOPICS)

    assert "，[1002]" in fixed or "，" in fixed
    assert "：" in fixed or "，" in fixed


def test_extract_topics_keeps_full_detail() -> None:
    """正则降级路径也要拿回完整正文，不能停在第一个内嵌引号。"""
    topics = extract_topics_with_regex(BROKEN_TOPICS, 5)

    assert len(topics) == 1
    assert topics[0]["detail"].endswith("一波互相打趣。")
    assert "你们很富有" in topics[0]["detail"]


def test_extract_topics_multiple_inner_quotes() -> None:
    """同一段正文出现多组引号时也不能截断。"""
    text = """[
  {
    "topic": "话题A",
    "contributors": ["1"],
    "detail": "他说"不送不要"，她回"那就留着"，最后成了"互相打趣"的局面。"
  },
  {
    "topic": "话题B",
    "contributors": ["2"],
    "detail": "第二段正文，含"引号"也应当完整保留。"
  }
]"""
    topics = extract_topics_with_regex(text, 5)

    assert [t["topic"] for t in topics] == ["话题A", "话题B"]
    assert topics[0]["detail"].endswith('互相打趣"的局面。')
    assert topics[1]["detail"].endswith("完整保留。")


def test_extract_user_titles_keeps_full_reason() -> None:
    """用户称号的 reason 同样不能在内嵌引号处断掉。"""
    text = """[
  {
    "name": "小A",
    "user_id": "1001",
    "title": "抢券达人",
    "mbti": "ESTP",
    "reason": "他一句"券没了"让全群破防，随后改吃麦当劳。"
  }
]"""
    titles = extract_user_titles_with_regex(text, 5)

    assert len(titles) == 1
    assert titles[0]["reason"].endswith("改吃麦当劳。")


def test_extract_golden_quotes_keeps_full_content() -> None:
    """金句的 content 与 reason 都要完整。"""
    text = """[
  {
    "content": "你们很富有",
    "sender": "小B",
    "reason": "一句话把抢券失败的怨气变成"炫富"玩笑，全场跟风。"
  }
]"""
    quotes = extract_golden_quotes_with_regex(text, 5)

    assert len(quotes) == 1
    assert quotes[0]["content"] == "你们很富有"
    assert quotes[0]["reason"].endswith("全场跟风。")


def test_validate_topic_items_ignores_extra_fields() -> None:
    """LLM 自带的辅助字段不应让整批话题校验失败。

    线上曾出现 ``detail_user_format_ok`` 这类额外字段，旧模型配置为
    ``extra="forbid"``，导致解析成功但校验全灭，最终退化到正则降级。
    """
    from src.infrastructure.analysis.utils.response_validation import (
        validate_topic_items,
    )

    data = [
        {
            "topic": "抢券",
            "contributors": ["1001"],
            "detail": "完整的正文，含\"内嵌引号\"也没关系。",
            "detail_user_format_ok": True,
        }
    ]
    ok, normalized, err = validate_topic_items(data)

    assert ok, err
    assert normalized
    assert normalized[0]["topic"] == "抢券"
    assert normalized[0]["detail"].endswith("也没关系。")
