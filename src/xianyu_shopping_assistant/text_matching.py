from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from enum import Enum, auto
from typing import Final, cast

_CLAUSE_SEPARATORS: Final = frozenset(",，。；;！!？?\r\n")
_MAX_RICH_TITLE_PARTS: Final = 20
_PREFIX_NEGATION_PATTERN: Final = re.compile(
    r"(?:(?P<uncertain>(?:(?:尚不能|尚无法|不能|无法|不敢|难以)"
    r"(?:百分百|完全|明确|确实|绝对)?(?:保证|确认|确定)|不保证|未必|不一定|不确定有|"
    r"不确定|不明确|有可能|可能|也许|大概|是否|不能说|不能算|难说|有))"
    r"(?:真的|完全|确实|绝对|百分百|一定)?|"
    r"(?P<explicit>(?:并不是|不是|并非)(?:真的|完全|确实|绝对)?|不能|不(?=无)))?"
    r"(?P<negation>并没有|没有|没|从未|未曾|未|无|不含|不带|缺少|未配|不提供|不附|不存在|零)"
    r"(?:发现|检测|检测到|检测出|查出|查到|看出|见到|见|出现|存在|附带|达到|提供|保留|"
    r"包括|包含|任何|啥|明显|相关|完整|配套|可用|原装|随附|对应|过|的)*$"
)
_PREFIX_PRESENCE_UNCERTAINTY_PATTERN: Final = re.compile(
    r"(?:(?:可能|也许|不确定|不一定|未必|不能确认|无法确认|不能保证|无法保证|不敢保证)"
    r"(?:有|存在|包含)|是否有|是否存在|是否包含|有无|能否确认有|不确定是否有)$"
)
_SUFFIX_NEGATION_PATTERN: Final = re.compile(
    r"^(?:(?:记录|痕迹|问题|情况|状态)?(?:尚未发现|未发现|没有发现|未见|没见|未检测到|未检测出|"
    r"未查出|没查出)(?:过)?|无(?:记录|痕迹|问题|情况|状态)?|"
    r"(?:已经|已|被|也)?(?:丢失|遗失|缺失|丢了|没了|找不到|不存在)(?:了)?|"
    r"(?:(?:已经|已|仍然|仍|也|都|确实|明确|确定|肯定|完全|绝对|实际|实际上|并)?"
    r"(?:没有|不存在|无)(?:了)?|不含|不带|不在))$"
)
_SUFFIX_UNCERTAINTY_PATTERN: Final = re.compile(
    r"^(?:(?:可能|也许|未必|不一定|大概|不确定)(?:不存在|没有|不在)|"
    r"(?:情况|状态|记录|痕迹|问题)?(?:尚不|不|无法|不能|难以|未能)(?:确定|明确|清楚|保证|可知)|"
    r"(?:有无|是否有|是否存在|是否包含)(?:未知|不明|不确定)?|(?:情况|状态)?(?:未知|不明|存疑))"
)


class _TermPresence(Enum):
    NONE = auto()
    NEGATED = auto()
    UNCERTAIN = auto()
    PRESENT = auto()


def normalize_match_text(value: str) -> str:
    """将用户条件和公开商品文本规范化为稳定匹配形式。"""
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(character for character in normalized if character.isalnum())


def contains_unnegated_term(field: str, term: str) -> bool:
    """仅在同一分句内至少存在一个明确正向词项时返回真。"""
    return _term_presence(field, term) is _TermPresence.PRESENT


def contains_exclusion_evidence(field: str, term: str) -> bool:
    """排除条件把明确正向或无法保证不存在的词项都视为证据。"""
    return _term_presence(field, term) in {_TermPresence.PRESENT, _TermPresence.UNCERTAIN}


def _term_presence(field: str, term: str) -> _TermPresence:
    normalized_term = normalize_match_text(term)
    if not normalized_term:
        return _TermPresence.NONE
    context = _normalize_match_context(field)
    search_from = 0
    best = _TermPresence.NONE
    while (start := context.find(normalized_term, search_from)) >= 0:
        end = start + len(normalized_term)
        clause_start = max(
            (context.rfind(separator, 0, start) for separator in _CLAUSE_SEPARATORS),
            default=-1,
        )
        following_separators = tuple(
            position for separator in _CLAUSE_SEPARATORS if (position := context.find(separator, end)) >= 0
        )
        clause_end = min(following_separators, default=len(context))
        prefix = context[clause_start + 1 : start]
        suffix = context[end:clause_end]
        presence = _occurrence_presence(prefix, suffix)
        if presence is _TermPresence.PRESENT:
            return presence
        if presence is _TermPresence.UNCERTAIN or (presence is _TermPresence.NEGATED and best is _TermPresence.NONE):
            best = presence
        search_from = end
    return best


def matching_unnegated_terms(
    terms: Sequence[str],
    fields: Sequence[str],
) -> tuple[str, ...]:
    """按输入顺序返回在任一公开字段中明确出现的未否定词项。"""
    return tuple(term for term in terms if any(contains_unnegated_term(field, term) for field in fields))


def normalize_rich_title_text(value: object, *, maximum_length: int) -> str | None:
    """只拼接 richTitle 的有界 Text 分段，并兼容旧字符串形态。"""
    if type(maximum_length) is not int or maximum_length < 1:
        raise ValueError("richTitle 文本上限必须是正整数。")
    if type(value) is str:
        raw_text = value
    elif isinstance(value, list):
        fragments: list[str] = []
        for raw_part in cast(list[object], value)[:_MAX_RICH_TITLE_PARTS]:
            if not isinstance(raw_part, Mapping):
                continue
            part = cast(Mapping[object, object], raw_part)
            part_type = part.get("type")
            if type(part_type) is not str or part_type.casefold() != "text":
                continue
            raw_data = part.get("data")
            if not isinstance(raw_data, Mapping):
                continue
            text = cast(Mapping[object, object], raw_data).get("text")
            if type(text) is str and text.strip():
                fragments.append(text)
        if not fragments:
            return None
        raw_text = " ".join(fragments)
    else:
        return None
    normalized = " ".join(unicodedata.normalize("NFKC", raw_text).strip().split())
    return normalized[:maximum_length] or None


def _normalize_match_context(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", value).casefold()
    return "".join(character for character in normalized if character.isalnum() or character in _CLAUSE_SEPARATORS)


def _occurrence_presence(prefix: str, suffix: str) -> _TermPresence:
    prefix_match = _PREFIX_NEGATION_PATTERN.search(prefix)
    if prefix_match is not None:
        if prefix_match.group("uncertain") is not None:
            return _TermPresence.UNCERTAIN
        if prefix_match.group("explicit") is not None:
            return _TermPresence.PRESENT
        return _TermPresence.NEGATED
    if _PREFIX_PRESENCE_UNCERTAINTY_PATTERN.search(prefix) is not None:
        return _TermPresence.UNCERTAIN
    if _SUFFIX_UNCERTAINTY_PATTERN.search(suffix) is not None:
        return _TermPresence.UNCERTAIN
    if _SUFFIX_NEGATION_PATTERN.search(suffix) is not None:
        return _TermPresence.NEGATED
    return _TermPresence.PRESENT
