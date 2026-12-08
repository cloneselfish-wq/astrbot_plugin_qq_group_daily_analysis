"""
JSON处理工具模块
提供JSON解析、修复和正则提取功能
"""

from __future__ import annotations

import json
import re

from ....shared.type_guards import is_object_list, is_string_mapping
from ....utils.logger import logger


def _legacy_fix_json(text: str) -> str:
    """
    旧的暴力修复实现，仅作为最后一层兜底。

    它会全局替换中文标点、并用贪婪正则把整段文本当成一个字符串统一转义引号，
    对正文有破坏性（中文逗号会变英文逗号），只在温和修复全部失败时启用。

    Args:
        text: 需要修复的JSON文本

    Returns:
        修复后的JSON文本
    """
    try:
        # 1. 移除markdown代码块标记
        text = re.sub(r"```json\s*", "", text)
        text = re.sub(r"```\s*$", "", text)

        # 2. 基础清理
        text = text.replace("\n", " ").replace("\r", " ")
        text = re.sub(r"\s+", " ", text)

        # 3. 替换中文符号为英文符号（修复）
        # 中文引号 -> 英文引号
        text = text.replace("“", '"').replace("”", '"')
        text = text.replace("‘", "'").replace("’", "'")
        # 中文逗号 -> 英文逗号
        text = text.replace("，", ",")
        # 中文冒号 -> 英文冒号
        text = text.replace("：", ":")
        # 中文括号 -> 英文括号
        text = text.replace("（", "(").replace("）", ")")
        text = text.replace("【", "[").replace("】", "]")

        # 4. 处理字符串内容中的特殊字符
        # 转义字符串内的双引号
        def escape_quotes_in_strings(match: re.Match[str]) -> str:
            content = match.group(1)
            # 转义内部的双引号
            content = content.replace('"', '\\"')
            return f'"{content}"'

        # 先处理字段值中的引号
        text = re.sub(r'"([^"]*(?:"[^"]*)*)"', escape_quotes_in_strings, text)

        # 5. 修复截断的JSON
        if not text.endswith("]"):
            last_complete = text.rfind("}")
            if last_complete > 0:
                text = text[: last_complete + 1] + "]"

        # 6. 修复常见的JSON格式问题
        # 1. 修复缺失的逗号
        text = re.sub(r"}\s*{", "}, {", text)

        # 2. 确保字段名有引号（仅在对象开始或逗号后，避免破坏字符串值）
        def quote_field_names(match: re.Match[str]) -> str:
            prefix = match.group(1)
            key = match.group(2)
            return f'{prefix}"{key}":'

        # 只在 { 或 , 后面匹配字段名，避免在字符串值中误匹配
        text = re.sub(r"([{,]\s*)([a-zA-Z_][a-zA-Z0-9_]*)\s*:", quote_field_names, text)

        # 3. 移除多余的逗号
        text = re.sub(r",\s*}", "}", text)
        text = re.sub(r",\s*]", "]", text)

        return text.strip()

    except Exception as e:
        logger.error(f"JSON修复失败: {e}")
        return text


_STRING_END_CHARS = ",}]:"
"""字符串结束引号后面允许出现的字符（忽略空白）。"""


def _escape_inner_quotes(text: str) -> str:
    """给 JSON 字符串值里未转义的内层双引号补上反斜杠。

    LLM 经常在正文里直接写英文引号，例如 ``"detail": "...还引发了"你们很富有"..."``，
    整个 JSON 因此非法。旧实现用一个贪婪正则把整段文本当成单个字符串再统一转义，
    结果连结构引号也被转义，JSON 彻底报废，最终只能落到正则降级并截断正文。

    这里改成状态机：只在“已经在字符串内部”时判断遇到的 ``"`` 是结束引号还是正文引号。
    判据是其后（跳过空白）紧跟 ``,`` ``}`` ``]`` 或 ``:`` 才算结束，否则按正文引号转义。

    Args:
        text: 原始文本。

    Returns:
        内层引号已转义的文本。
    """
    out: list[str] = []
    i = 0
    total = len(text)
    in_string = False
    while i < total:
        char = text[i]

        if not in_string:
            out.append(char)
            if char == '"':
                in_string = True
            i += 1
            continue

        if char == "\\":
            out.append(char)
            if i + 1 < total:
                out.append(text[i + 1])
            i += 2
            continue

        if char != '"':
            out.append(char)
            i += 1
            continue

        probe = i + 1
        while probe < total and text[probe] in " \t\r\n":
            probe += 1
        if probe >= total or text[probe] in _STRING_END_CHARS:
            out.append(char)
            in_string = False
        else:
            out.append('\\"')
        i += 1
    return "".join(out)


def _strip_code_fence(text: str) -> str:
    """去掉 markdown 代码块围栏并裁剪首尾空白。"""
    cleaned = re.sub(r"```(?:json)?\s*", "", text)
    cleaned = re.sub(r"```\s*$", "", cleaned)
    return cleaned.strip()


def _close_truncated_array(text: str) -> str:
    """若 JSON 数组被截断，补到最后一个完整的对象。"""
    if not text or text.endswith("]"):
        return text
    last_object = text.rfind("}")
    if last_object > 0:
        return text[: last_object + 1] + "]"
    return text


def _structural_repair(text: str, *, normalize_cjk_quotes: bool) -> str:
    """修复常见的 JSON 结构问题，尽量不动正文标点。

    Args:
        text: 去掉代码围栏后的文本。
        normalize_cjk_quotes: 是否把中文引号归一成英文引号（仅键值边界场景需要）。

    Returns:
        结构修复后的文本。
    """
    if normalize_cjk_quotes:
        text = text.replace("“", '"').replace("”", '"')
    text = _escape_inner_quotes(text)
    text = re.sub(r"}\s*\{", "}, {", text)
    text = re.sub(r"]\s*\{", "], {", text)
    text = re.sub(r",\s*}", "}", text)
    text = re.sub(r",\s*]", "]", text)
    return _close_truncated_array(text).strip()


def _is_loadable(text: str) -> bool:
    """判断文本能否被 ``json.loads`` 直接解析。"""
    try:
        json.loads(text)
        return True
    except Exception:
        return False


def fix_json(text: str) -> str:
    """修复 JSON 格式问题，返回最可能被解析成功的文本。

    依次尝试：原文 → 温和结构修复 → 中文引号归一 + 结构修复 → 旧的暴力修复。
    第一份能通过 ``json.loads`` 的结果会被直接返回，因此稳定合法的 JSON 不会被
    任何替换污染（尤其是正文里的中文逗号与引号）。

    Args:
        text: 需要修复的JSON文本

    Returns:
        修复后的JSON文本
    """
    try:
        cleaned = _strip_code_fence(text)
        candidates = [
            cleaned,
            _structural_repair(cleaned, normalize_cjk_quotes=False),
            _structural_repair(cleaned, normalize_cjk_quotes=True),
        ]
        for candidate in candidates:
            if candidate and _is_loadable(candidate):
                return candidate
        return _legacy_fix_json(text)
    except Exception as e:
        logger.error(f"JSON修复失败: {e}")
        return text


def _parse_json_with_pattern(
    result_text: str, pattern: str, data_type: str, expected_type_name: str = "数据"
) -> tuple[bool, object, str | None]:
    """
    通用内部 JSON 解析逻辑，包含提取、直接解析、修复后重试。
    """
    fixed_json_text = None
    try:
        # 1. 基础清理：去除 markdown 代码块标记
        clean_text = result_text.strip()
        clean_text = re.sub(r"```(?:json)?\s*", "", clean_text)
        clean_text = re.sub(r"```\s*$", "", clean_text)

        # 2. 提取 JSON 部分
        json_match = re.search(pattern, clean_text, re.DOTALL)
        if not json_match:
            error_msg = f"{data_type}响应中未找到JSON{expected_type_name}"
            logger.warning(error_msg)
            return False, None, error_msg

        json_text = json_match.group()
        logger.debug(f"{data_type}分析JSON原文: {json_text[:500]}...")

        # 3. 尝试直接解析
        try:
            data: object = json.loads(json_text)
            count_info = f"，包含 {len(data)} 条数据" if is_object_list(data) else ""
            logger.debug(f"{data_type}直接解析成功{count_info}")
            return True, data, None
        except json.JSONDecodeError:
            logger.debug(f"{data_type}直接解析失败，尝试修复JSON...")

        # 4. 修复后重试
        fixed_json_text = fix_json(json_text)
        # 修复后需要重新提取，因为 fix_json 可能会改变文本结构（例如补齐括号）
        fixed_match = re.search(pattern, fixed_json_text, re.DOTALL)
        if fixed_match:
            try:
                data = json.loads(fixed_match.group())
                count_info = (
                    f"，包含 {len(data)} 条数据" if is_object_list(data) else ""
                )
                logger.debug(f"{data_type}修复后解析成功{count_info}")
                return True, data, None
            except json.JSONDecodeError as e:
                error_msg = f"{data_type}JSON修复后解析仍失败: {e}"
                logger.warning(error_msg)
                return False, None, error_msg

        error_msg = f"{data_type}修复后未找到JSON{expected_type_name}"
        return False, None, error_msg

    except Exception as e:
        error_msg = f"{data_type}解析异常: {e}"
        logger.error(error_msg)
        return False, None, error_msg


def parse_json_response(
    result_text: str, data_type: str
) -> tuple[bool, list[dict[str, object]] | None, str | None]:
    """
    统一的JSON解析方法（用于JSON数组响应）
    """
    success, data, err = _parse_json_with_pattern(
        result_text, r"\[.*\]", data_type, expected_type_name="数组"
    )
    if success and is_object_list(data):
        items: list[dict[str, object]] = []
        for item in data:
            if not is_string_mapping(item):
                return False, None, f"{data_type}响应数组中包含非对象条目"
            items.append(item)
        return True, items, None
    return False, None, err


def parse_json_object_response(
    result_text: str, data_type: str
) -> tuple[bool, dict[str, object] | None, str | None]:
    """
    统一的JSON解析方法（用于JSON对象响应）
    """
    success, data, err = _parse_json_with_pattern(
        result_text, r"\{.*\}", data_type, expected_type_name="对象"
    )
    if success and is_string_mapping(data):
        return True, data, None
    return False, None, err


def _clean_json_string(text: str) -> str:
    """
    清理 JSON 字符串中的转义字符，用于正则提取后的数据清洗。
    """
    return text.replace('\\"', '"').replace("\\n", " ").replace("\\t", " ")


def extract_topics_with_regex(
    result_text: str, max_topics: int
) -> list[dict[str, object]]:
    """
    使用正则表达式提取话题信息

    Args:
        result_text: 需要提取的文本
        max_topics: 最大话题数量

    Returns:
        话题数据列表
    """
    try:
        # 更强的正则表达式提取话题信息，处理转义字符
        # 匹配每个完整的话题对象。
        # 关键点：detail 用非贪婪 (.*?) 配后瞻锚定后续字段，这样正文里的半角双引号
        # （LLM 常直接写 "xxx" 而不转义）不会再被当成字符串边界把正文切断。
        topic_pattern = (
            r'\{\s*"topic"\s*:\s*"([^"]*(?:\\.[^"]*)*)"\s*,\s*'
            r'"contributors"\s*:\s*\[(.*?)\]\s*,\s*'
            r'"detail"\s*:\s*"(.*?)"\s*'
            r'(?=,\s*"[A-Za-z_][A-Za-z0-9_]*"\s*:|\}\s*)'
        )
        matches = re.findall(topic_pattern, result_text, re.DOTALL)

        if not matches:
            # 尝试更宽松的匹配（字段顺序可能不同）
            topic_pattern = (
                r'"topic"\s*:\s*"([^"]*(?:\\.[^"]*)*)"[^}]*?'
                r'"contributors"\s*:\s*\[(.*?)\]'
                r'[^}]*?"detail"\s*:\s*"(.*?)"\s*'
                r'(?=,\s*"[A-Za-z_][A-Za-z0-9_]*"\s*:|\}\s*$)'
            )
            matches = re.findall(topic_pattern, result_text, re.DOTALL)

        topics: list[dict[str, object]] = []
        for match in matches[:max_topics]:
            topic_name = match[0].strip()
            contributors_str = match[1].strip()
            detail = _clean_json_string(match[2].strip())

            # 解析参与者列表
            contributors = [
                contrib.strip()
                for contrib in re.findall(r'"([^"]+)"', contributors_str)
            ] or ["群友"]

            topics.append(
                {
                    "topic": topic_name,
                    "contributors": contributors[:5],  # 最多5个参与者
                    "detail": detail,
                }
            )

        logger.debug(f"话题正则表达式提取成功，提取到 {len(topics)} 条有效话题内容")
        return topics

    except Exception as e:
        logger.error(f"话题正则表达式提取失败: {e}")
        return []


def extract_user_titles_with_regex(
    result_text: str, max_count: int
) -> list[dict[str, object]]:
    """
    使用正则表达式提取用户称号信息

    Args:
        result_text: 需要提取的文本
        max_count: 最大提取数量

    Returns:
        用户称号数据列表
    """
    try:
        titles: list[dict[str, object]] = []

        # 正则模式：匹配完整的用户称号对象
        pattern = (
            r'\{\s*"name"\s*:\s*"([^"]*(?:\\.[^"]*)*)"\s*,\s*'
            r'"user_id"\s*:\s*"([^"]+)"\s*,\s*'
            r'"title"\s*:\s*"([^"]*(?:\\.[^"]*)*)"\s*,\s*'
            r'"mbti"\s*:\s*"([^"]+)"\s*,\s*'
            r'"reason"\s*:\s*"(.*?)"\s*\}'
        )
        matches = re.findall(pattern, result_text, re.DOTALL)

        if not matches:
            # 尝试更宽松的匹配（字段顺序可变）
            pattern = (
                r'"name"\s*:\s*"([^"]*(?:\\.[^"]*)*)"[^}]*?'
                r'"user_id"\s*:\s*"([^"]+)"[^}]*?'
                r'"title"\s*:\s*"([^"]*(?:\\.[^"]*)*)"[^}]*?'
                r'"mbti"\s*:\s*"([^"]+)"[^}]*?'
                r'"reason"\s*:\s*"(.*?)"\s*\}'
            )
            matches = re.findall(pattern, result_text, re.DOTALL)

        for match in matches[:max_count]:
            name = match[0].strip()
            user_id = match[1].strip()
            title = match[2].strip()
            mbti = match[3].strip()
            reason = _clean_json_string(match[4].strip())

            titles.append(
                {
                    "name": name,
                    "user_id": user_id,
                    "title": title,
                    "mbti": mbti,
                    "reason": reason,
                }
            )

        logger.debug(f"用户称号正则表达式提取成功，提取到 {len(titles)} 条有效用户称号")
        return titles

    except Exception as e:
        logger.error(f"用户称号正则表达式提取失败: {e}")
        return []


def extract_golden_quotes_with_regex(
    result_text: str, max_count: int
) -> list[dict[str, object]]:
    """
    使用正则表达式提取金句信息

    Args:
        result_text: 需要提取的文本
        max_count: 最大提取数量

    Returns:
        金句数据列表
    """
    try:
        quotes: list[dict[str, object]] = []

        # 正则模式：匹配完整的金句对象
        pattern = (
            r'\{\s*"content"\s*:\s*"(.*?)"\s*,\s*'
            r'"sender"\s*:\s*"([^"]*(?:\\.[^"]*)*)"\s*,\s*'
            r'"reason"\s*:\s*"(.*?)"\s*\}'
        )
        matches = re.findall(pattern, result_text, re.DOTALL)

        if not matches:
            # 尝试更宽松的匹配（字段顺序可变）
            pattern = (
                r'"content"\s*:\s*"(.*?)"\s*,\s*'
                r'"sender"\s*:\s*"([^"]*(?:\\.[^"]*)*)"\s*,\s*'
                r'"reason"\s*:\s*"(.*?)"\s*\}'
            )
            matches = re.findall(pattern, result_text, re.DOTALL)

        for match in matches[:max_count]:
            content = _clean_json_string(match[0].strip())
            sender = match[1].strip()
            reason = _clean_json_string(match[2].strip())

            quotes.append({"content": content, "sender": sender, "reason": reason})

        logger.debug(f"金句正则表达式提取成功，提取到 {len(quotes)} 条有效金句")
        return quotes

    except Exception as e:
        logger.error(f"金句正则表达式提取失败: {e}")
        return []


def extract_quality_with_regex(result_text: str) -> dict[str, object] | None:
    """
    使用正则表达式提取聊天质量分析数据

    当 JSON 解析失败时作为降级方案使用。

    Args:
        result_text: LLM 返回的原始文本

    Returns:
        解析后的质量分析字典，失败返回 None
    """
    try:
        title_m = re.search(r'"title"\s*:\s*"([^"]*(?:\\.[^"]*)*)"', result_text)
        subtitle_m = re.search(r'"subtitle"\s*:\s*"([^"]*(?:\\.[^"]*)*)"', result_text)
        summary_m = re.search(r'"summary"\s*:\s*"([^"]*(?:\\.[^"]*)*)"', result_text)

        # Extract dimensions array
        dims_match = re.search(r'"dimensions"\s*:\s*\[(.*)\]', result_text, re.DOTALL)
        dims: list[dict[str, object]] = []
        if dims_match:
            dim_objects = re.findall(
                r'\{[^}]*"name"\s*:\s*"([^"]*)"[^}]*'
                r'"percentage"\s*:\s*([\d.]+)[^}]*'
                r'"comment"\s*:\s*"([^"]*(?:\\.[^"]*)*)"[^}]*\}',
                dims_match.group(1),
            )
            for dm in dim_objects:
                dims.append(
                    {
                        "name": dm[0],
                        "percentage": float(dm[1]),
                        "comment": dm[2],
                    }
                )

        if not dims:
            logger.warning("聊天质量正则提取未找到有效维度数据")
            return None

        data: dict[str, object] = {
            "title": title_m.group(1) if title_m else "聊天质量锐评",
            "subtitle": subtitle_m.group(1) if subtitle_m else "今天的群里发生了什么？",
            "dimensions": dims,
            "summary": summary_m.group(1) if summary_m else "今天也是充满活力的一天。",
        }

        logger.debug(f"聊天质量正则表达式提取成功，提取到 {len(dims)} 个维度")
        return data

    except Exception as e:
        logger.error(f"聊天质量正则表达式提取失败: {e}")
        return None
