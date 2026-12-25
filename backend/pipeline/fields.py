"""Critical fields extraction and comparison (amounts, %, dates, negations, confusables) (§3.3)."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from itertools import zip_longest
from typing import Any

_PERCENT_RE = re.compile(r"(?<![\d.])(-?\d{1,3}(?:,\d{3})*(?:\.\d+)?|-?\d+(?:\.\d+)?)\s*(%|％|个百分点)")
_DATE_YMD_RE = re.compile(
    r"(\d{4})\s*(?:年|[-/\.])\s*(\d{1,2})\s*(?:月|[-/\.])\s*(\d{1,2})\s*日?"
)
_DATE_DAY_RE = re.compile(r"(?<!\d)(\d{1,2})\s*日")
_SCORE_BREAK = r"[ \t]*\r?\n[ \t]*"
_SCORE_RE = re.compile(
    r"(?:最高(?:可)?(?:得分?(?:为)?|为)?|最多可得|满分(?:为)?|得分(?:为)?|得|(?<!预)计|扣|加"
    rf"|[（(](?:{_SCORE_BREAK})?(?=[^()（）\r\n]*分[ \t]*[）)]))[ \t]*"
    r"(?P<number>\d{1,3}(?:\.\d+)?"
    # 表格行内的软换行可能变成空格。仅在评分语境和小数位完整时接受，禁止跨列。
    r"|\d{1,2} \d\.\d+"
    rf"|(?:\d{_SCORE_BREAK}\d{{1,2}}|\d{{2}}{_SCORE_BREAK}\d)(?:\.\d+)?"
    rf"|\d{{1,3}}(?:\.{_SCORE_BREAK}|{_SCORE_BREAK}\.)\d+)"
    r"[ \t]*(?:\r?\n[ \t]*)?分(?!钟|之|贝|期|项|包)"
)
# OCR 可能把单位拆到下一行。允许一次换行，不跨制表符或空行拼接。
_AMOUNT_GAP = r"[^\S\t\r\n]*(?:\r?\n[^\S\t\r\n]*)?"
_AMOUNT_ARABIC_RE = re.compile(
    rf"(?:(人民币|RMB|USD|CNY|¥|￥|\$){_AMOUNT_GAP})?"
    r"(-?\d{1,3}(?:,\d{3})+(?:\.\d+)?|-?\d+\.\d+|-?\d+)"
    rf"(?:{_AMOUNT_GAP}((?:[亿万千百]{_AMOUNT_GAP})?元整?|万|亿))?"
)
_AMOUNT_FINANCIAL_CONTEXT_RE = re.compile(
    r"(?:金额|报价|总价|单价|预算|限价|合价|价款|费用|保证金|押金|合同价|中标价|投标价|"
    r"总额|总计|合计|小计|付费|支付|罚款|违约金|赔付|赔偿|标底|概算|估算|资费|款项|"
    r"实付|应付|实收|应收|人民币|RMB|CNY|USD)[ \t]*[：:为是]?[ \t]*$"
)
_NON_MONEY_SUFFIX_RE = re.compile(
    r"^\s*(?:年|月|日|号|条|款|项|章|节|页|份|个|次|人|名|台|套|件|批|种|类|家|处|所|"
    r"天|周|小时|分钟|秒|米|厘米|毫米|千米|公里|平方米|㎡|m²|吨|千克|公斤|克|升|毫升|"
    r"度|倍|分|级|版|层|栋|室|楼|区|县|市|省|%|％|‰)"
)
_CNY_SCALES = {
    "元": 1,
    "百元": 100,
    "千元": 1_000,
    "万": 10_000,
    "万元": 10_000,
    "亿": 100_000_000,
    "亿元": 100_000_000,
}

_CN_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "壹": 1, "二": 2, "贰": 2, "两": 2,
    "三": 3, "叁": 3, "四": 4, "肆": 4, "五": 5, "伍": 5,
    "六": 6, "陆": 6, "七": 7, "柒": 7, "八": 8, "捌": 8, "九": 9, "玖": 9,
}
_CN_SMALL_UNITS = {"十": 10, "拾": 10, "百": 100, "佰": 100, "千": 1000, "仟": 1000}
_CN_BIG_UNITS = {"万": 10_000, "亿": 100_000_000}
_CN_DIGIT_CHARS = "".join(_CN_DIGITS)
_CN_UPPER_DIGITS = "零壹贰叁肆伍陆柒捌玖"
_CN_UPPER = rf"[{_CN_UPPER_DIGITS}拾佰仟万亿]"
# 大写金额内部只允许一处空白，且断点须紧邻进位单位，避免把独立序号拼到金额里。
_CN_UPPER_BREAK = rf"(?=\s)(?:(?<=[拾佰仟万亿]){_AMOUNT_GAP}|{_AMOUNT_GAP}(?=[拾佰仟万亿]))"
# 中文金额须以数位或“十、拾”开头，避免将“12万元”的单位单独解析为零元。
_CN_AMOUNT_RE = re.compile(
    rf"([{_CN_UPPER_DIGITS}拾]{_CN_UPPER}*{_CN_UPPER_BREAK}{_CN_UPPER}+"
    rf"|[{_CN_DIGIT_CHARS}十拾][{_CN_DIGIT_CHARS}十拾百佰千仟万亿]*){_AMOUNT_GAP}元"
    rf"(?:{_AMOUNT_GAP}(?P<jiao>[{_CN_DIGIT_CHARS}])角)?"
    rf"(?:{_AMOUNT_GAP}[零〇]?(?P<fen>[{_CN_DIGIT_CHARS}])分(?!钟|之|贝|期|项|包))?"
    r"整?"
)

_NEGATION_POLARITY: dict[str, tuple[str, str]] = {
    "不得": ("permission", "PROHIBITED"),
    "禁止": ("permission", "PROHIBITED"),
    "严禁": ("permission", "PROHIBITED"),
    "不可以": ("permission", "PROHIBITED"),
    "可以": ("permission", "PERMITTED"),
    "允许": ("permission", "PERMITTED"),
    "应当": ("obligation", "REQUIRED"),
    "必须": ("obligation", "REQUIRED"),
    "不必": ("obligation", "OPTIONAL"),
    "无需": ("obligation", "OPTIONAL"),
    "不含": ("inclusion", "EXCLUDED"),
    "不包含": ("inclusion", "EXCLUDED"),
    "包含": ("inclusion", "INCLUDED"),
    "含": ("inclusion", "INCLUDED"),
    "MUST NOT": ("permission", "PROHIBITED"),
    "SHALL NOT": ("permission", "PROHIBITED"),
    "MAY": ("permission", "PERMITTED"),
}

_NEGATION_RE = re.compile(
    "|".join(re.escape(k) for k in sorted(_NEGATION_POLARITY.keys(), key=len, reverse=True))
)

_CONFUSABLE_GROUPS: dict[str, str] = {
    "期末": "period_end_confusable",
    "期未": "period_end_confusable",
    "定金": "deposit_confusable",
    "订金": "deposit_confusable",
    "权利": "right_power_confusable",
    "权力": "right_power_confusable",
    "截至": "deadline_confusable",
    "截止": "deadline_confusable",
}
_CONFUSABLE_RE = re.compile("|".join(re.escape(k) for k in _CONFUSABLE_GROUPS))


@dataclass(frozen=True)
class CriticalField:
    field_type: str  # "percentage" | "amount" | "score" | "date" | "negation" | "confusable"
    raw_text: str
    canonical_value: str | None
    unit_or_currency: str | None
    char_start: int
    char_end: int
    context: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "field_type": self.field_type,
            "raw_text": self.raw_text,
            "canonical_value": self.canonical_value,
            "unit_or_currency": self.unit_or_currency,
            "char_start": self.char_start,
            "char_end": self.char_end,
            "context": self.context,
        }


@dataclass(frozen=True)
class FieldDiff:
    field_type: str
    old_field: CriticalField | None
    new_field: CriticalField | None
    format_only: bool
    explanation: str


def join_score_lines(lines: list[str]) -> list[str]:
    """跨行分值随同一段对齐，保留换行以维持正文坐标。"""
    joined: list[str] = []
    for line in lines:
        if joined and (line.startswith(("分", ".")) or line[:1].isdecimal()):
            previous = joined[-1]
            pair = previous + "\n" + line
            if any(m.start() < len(previous) < m.end() for m in _SCORE_RE.finditer(pair)):
                joined[-1] = pair
                continue
        joined.append(line)
    return joined


def _canonical_decimal_str(dec: Decimal) -> str:
    """Format Decimal cleanly without scientific notation or trailing fractional zeros (120000.00 -> '120000')."""
    normalized = dec.normalize()
    s = format(normalized, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def _parse_chinese_number(text: str) -> Decimal | None:
    total = 0
    section = 0
    num = 0
    has_any = False
    for ch in text:
        if ch in _CN_DIGITS:
            num = _CN_DIGITS[ch]
            has_any = True
        elif ch in _CN_SMALL_UNITS:
            unit = _CN_SMALL_UNITS[ch]
            if num == 0 and unit == 10 and section == 0:
                num = 1
            section += num * unit
            num = 0
            has_any = True
        elif ch in _CN_BIG_UNITS:
            unit = _CN_BIG_UNITS[ch]
            section = (section + num) * unit
            total += section
            section = 0
            num = 0
            has_any = True
        else:
            return None
    if not has_any:
        return None
    return Decimal(total + section + num)


def _extract_context(text: str, start: int, end: int, radius: int = 12) -> str:
    return text[max(0, start - radius) : min(len(text), end + radius)]


def _span_overlaps(span: tuple[int, int], occupied: list[tuple[int, int]]) -> bool:
    s0, s1 = span
    return any(s0 < o1 and o0 < s1 for o0, o1 in occupied)


def extract_critical_fields(text: str) -> list[CriticalField]:
    """Extract percentages, dates, amounts, negation/modality words, and confusable terms (§3.3)."""
    fields: list[CriticalField] = []
    occupied_numeric: list[tuple[int, int]] = []

    # 1. Percentages first (so 1.25% is never misclassified as plain amount)
    for m in _PERCENT_RE.finditer(text):
        raw_num = m.group(1).replace(",", "")
        try:
            val = _canonical_decimal_str(Decimal(raw_num))
        except InvalidOperation:
            val = None
        occupied_numeric.append(m.span())
        fields.append(
            CriticalField(
                field_type="percentage",
                raw_text=m.group(0),
                canonical_value=val,
                unit_or_currency="%",
                char_start=m.start(),
                char_end=m.end(),
                context=_extract_context(text, m.start(), m.end()),
            )
        )

    # 2. Full YYYY-MM-DD / YYYY年MM月DD日 dates (mark occupied so digits aren't re-parsed as amounts)
    for m in _DATE_YMD_RE.finditer(text):
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            occupied_numeric.append(m.span())
            fields.append(
                CriticalField(
                    field_type="date",
                    raw_text=m.group(0),
                    canonical_value=f"{y:04d}-{mo:02d}-{d:02d}",
                    unit_or_currency=None,
                    char_start=m.start(),
                    char_end=m.end(),
                    context=_extract_context(text, m.start(), m.end()),
                )
            )

    for m in _DATE_DAY_RE.finditer(text):
        if _span_overlaps(m.span(), occupied_numeric):
            continue
        day = int(m.group(1))
        if 1 <= day <= 31:
            occupied_numeric.append(m.span())
            fields.append(
                CriticalField(
                    field_type="date",
                    raw_text=m.group(0),
                    canonical_value=f"DAY-{day:02d}",
                    unit_or_currency=None,
                    char_start=m.start(),
                    char_end=m.end(),
                    context=_extract_context(text, m.start(), m.end()),
                )
            )

    # 3. Chinese numeral amounts
    for m in _CN_AMOUNT_RE.finditer(text):
        val = _parse_chinese_number("".join(m.group(1).split()))
        if val is not None:
            cents = _CN_DIGITS.get(m["jiao"], 0) * 10 + _CN_DIGITS.get(m["fen"], 0)
            val += Decimal(cents) / 100
        occupied_numeric.append(m.span())
        fields.append(
            CriticalField(
                field_type="amount",
                raw_text=m.group(0),
                canonical_value=_canonical_decimal_str(val) if val is not None else None,
                unit_or_currency="CNY",
                char_start=m.start(),
                char_end=m.end(),
                context=_extract_context(text, m.start(), m.end()),
            )
        )

    # 分值须同时具备评分语境和单位，不能把相邻表格行的独立数字拼起来。
    for m in _SCORE_RE.finditer(text):
        start, end = m.span("number")
        raw = m.group("number")
        occupied_numeric.append((start, end))
        fields.append(
            CriticalField(
                field_type="score",
                raw_text=raw,
                canonical_value=_canonical_decimal_str(Decimal("".join(raw.split()))),
                unit_or_currency="分",
                char_start=start,
                char_end=end,
                context=_extract_context(text, start, end),
            )
        )

    # 同一正则的匹配互不重叠，只需顺序跳过已经归入其他字段的区间。
    occupied_numeric.sort()
    cursor = 0
    for m in _AMOUNT_ARABIC_RE.finditer(text):
        while cursor < len(occupied_numeric) and occupied_numeric[cursor][1] <= m.start():
            cursor += 1
        if cursor < len(occupied_numeric) and occupied_numeric[cursor][0] < m.end():
            continue
        curr = m.group(1)
        num_str = m.group(2)
        unit = "".join(m.group(3).split()).removesuffix("整") if m.group(3) else None
        if not curr and not unit:
            prev_ch = text[m.start() - 1] if m.start() > 0 else ""
            next_ch = text[m.end()] if m.end() < len(text) else ""
            # 排除章节编号（如 1.1、1.2.3）、编码/文号/电话（如 2024-04、TC1509264）及非货币量词（如 2017年、300号）。
            if prev_ch in {".", "/", "-", "_"} or (prev_ch.isascii() and prev_ch.isalnum()):
                continue
            if next_ch in {".", "/", "_"} or (next_ch.isascii() and next_ch.isalnum()):
                continue
            if next_ch == "-" and m.end() + 1 < len(text) and text[m.end() + 1].isalnum():
                continue
            if _NON_MONEY_SUFFIX_RE.match(text[m.end() : m.end() + 8]):
                continue
            has_comma = "," in num_str
            if not has_comma:
                prefix = text[max(0, m.start() - 16) : m.start()]
                if not _AMOUNT_FINANCIAL_CONTEXT_RE.search(prefix):
                    continue
                digits_only = num_str.lstrip("-")
                if "." not in digits_only:
                    if len(digits_only) < 2 or (len(digits_only) == 4 and 1900 <= int(digits_only) <= 2099):
                        continue
                else:
                    # 裸小数无币种/单位时，拒绝类似条款编号（如 "费用 11.1 投标人"）的 1 位小数，保留 2 位财务小数如 1250.00。
                    frac = digits_only.split(".", 1)[1]
                    if len(frac) != 2:
                        continue
        try:
            dec = Decimal(num_str.replace(",", ""))
        except InvalidOperation:
            continue
        scale = _CNY_SCALES[unit] if unit else 1
        norm_unit = None
        if unit or curr in ("人民币", "RMB", "CNY", "¥", "￥"):
            norm_unit = "CNY"
        elif curr in ("USD", "$"):
            norm_unit = "USD"

        fields.append(
            CriticalField(
                field_type="amount",
                raw_text=m.group(0).strip(),
                canonical_value=_canonical_decimal_str(dec * scale),
                unit_or_currency=norm_unit,
                char_start=m.start(),
                char_end=m.end(),
                context=_extract_context(text, m.start(), m.end()),
            )
        )

    # 5. Negation / modality polarity terms
    for m in _NEGATION_RE.finditer(text):
        word = m.group(0)
        axis, polarity = _NEGATION_POLARITY[word]
        fields.append(
            CriticalField(
                field_type="negation",
                raw_text=word,
                canonical_value=f"{axis}:{polarity}",
                unit_or_currency=None,
                char_start=m.start(),
                char_end=m.end(),
                context=_extract_context(text, m.start(), m.end()),
            )
        )

    # 6. Confusable contract terms (期末/期未, 定金/订金, etc.)
    for m in _CONFUSABLE_RE.finditer(text):
        word = m.group(0)
        fields.append(
            CriticalField(
                field_type="confusable",
                raw_text=word,
                canonical_value=f"{_CONFUSABLE_GROUPS[word]}:{word}",
                unit_or_currency=None,
                char_start=m.start(),
                char_end=m.end(),
                context=_extract_context(text, m.start(), m.end()),
            )
        )

    fields.sort(key=lambda f: (f.char_start, f.char_end))
    return fields


def _field_pairs(old: list[CriticalField], new: list[CriticalField], align_insertions: bool):
    if not align_insertions or not old or not new or len(old) == len(new):
        yield from zip_longest(old, new)
        return
    # 同一格内增删字段时，用前后不变的值约束位置，避免后续金额全部错位。
    match = difflib.SequenceMatcher(
        None, [f.raw_text for f in old], [f.raw_text for f in new], autojunk=False
    )
    for tag, i, j, k, m in match.get_opcodes():
        if tag == "equal":
            continue
        if j - i == m - k:
            yield from zip(old[i:j], new[k:m], strict=True)
        else:
            yield from ((item, None) for item in old[i:j])
            yield from ((None, item) for item in new[k:m])


def compare_critical_fields(
    old_text: str, new_text: str, *, align_insertions: bool = False
) -> list[FieldDiff]:
    """Compare critical fields extracted from an aligned old/new text pair (§3.3)."""
    old_fields = extract_critical_fields(old_text)
    new_fields = extract_critical_fields(new_text)
    diffs: list[FieldDiff] = []

    by_type_old: dict[str, list[CriticalField]] = {}
    by_type_new: dict[str, list[CriticalField]] = {}
    for f in old_fields:
        by_type_old.setdefault(f.field_type, []).append(f)
    for f in new_fields:
        by_type_new.setdefault(f.field_type, []).append(f)

    _field_labels = {
        "amount": "金额",
        "date": "日期",
        "ratio": "比例",
        "percentage": "比例",
        "score": "评分",
        "negation": "极性/否定词",
        "confusable": "易混词",
    }

    for ftype in sorted(set(by_type_old.keys()) | set(by_type_new.keys())):
        label = _field_labels.get(ftype, ftype)
        o_list = by_type_old.get(ftype, [])
        n_list = by_type_new.get(ftype, [])
        for o_f, n_f in _field_pairs(o_list, n_list, align_insertions):
            if o_f is not None and n_f is not None:
                if o_f.raw_text == n_f.raw_text:
                    continue
                same_val = (
                    o_f.canonical_value is not None
                    and o_f.canonical_value == n_f.canonical_value
                    and o_f.unit_or_currency == n_f.unit_or_currency
                )
                if same_val:
                    diffs.append(
                        FieldDiff(
                            field_type=ftype,
                            old_field=o_f,
                            new_field=n_f,
                            format_only=True,
                            explanation=(
                                f"{label}格式变化：{o_f.raw_text} → {n_f.raw_text}"
                                f"（规范值一致：{o_f.canonical_value}）"
                            ),
                        )
                    )
                else:
                    diffs.append(
                        FieldDiff(
                            field_type=ftype,
                            old_field=o_f,
                            new_field=n_f,
                            format_only=False,
                            explanation=(
                                f"评分由 {o_f.canonical_value} 分改为 {n_f.canonical_value} 分"
                                if ftype == "score"
                                else f"{label}变化：{o_f.raw_text} → {n_f.raw_text}"
                            ),
                        )
                    )
            elif o_f is not None:
                diffs.append(
                    FieldDiff(
                        field_type=ftype,
                        old_field=o_f,
                        new_field=None,
                        format_only=False,
                        explanation=f"{label}已删除：{o_f.raw_text}",
                    )
                )
            elif n_f is not None:
                diffs.append(
                    FieldDiff(
                        field_type=ftype,
                        old_field=None,
                        new_field=n_f,
                        format_only=False,
                        explanation=f"{label}新增：{n_f.raw_text}",
                    )
                )

    return diffs
