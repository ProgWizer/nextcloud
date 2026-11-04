"""Deterministic monetary redaction floor; semantic checking still runs locally."""
import re

MARKER = "[СКРЫТО: Денежные суммы]"
SPACE = r"[ \t\u00a0\u202f]"
GAP = SPACE + "*"
SEP = SPACE + "+"
DIGITS = (rf"(?:\d{{1,3}}(?:,\d{{3}})+(?:\.\d+)?|\d{{1,3}}(?:\.\d{{3}})+(?:,\d+)?|"
          rf"(?:\d{{1,3}}(?:{SEP}\d{{3}})+|\d+)(?:[.,]\d+)?)")
WORDS = (
    r"ноль|нуль|один|одна|одно|одну|два|две|три|четыре|пять|шесть|семь|восемь|девять|"
    r"десять|одиннадцать|двенадцать|тринадцать|четырнадцать|пятнадцать|шестнадцать|"
    r"семнадцать|восемнадцать|девятнадцать|двадцать|тридцать|сорок|пятьдесят|"
    r"шестьдесят|семьдесят|восемьдесят|девяносто|сто|двести|триста|четыреста|"
    r"пятьсот|шестьсот|семьсот|восемьсот|девятьсот|полтора|полторы|полутора|"
    r"одного|одной|двух|тр[её]х|четыр[её]х|пяти|шести|семи|восьми|девяти|"
    r"десяти|одиннадцати|двенадцати|тринадцати|четырнадцати|пятнадцати|"
    r"шестнадцати|семнадцати|восемнадцати|девятнадцати|двадцати|тридцати|"
    r"сорока|пятидесяти|шестидесяти|семидесяти|восьмидесяти|девяноста|"
    r"ста|двухсот|тр[её]хсот|четыр[её]хсот|пятисот|шестисот|семисот|восьмисот|девятисот"
)
SCALE = (rf"(?:пол(?:{SEP}|-)?(?:тысячи|миллиона|миллиарда|триллиона)|"
         r"тысяч(?:а|и|у|е|ей|ам|ами|ах)?|(?:миллион|миллиард|триллион)(?:а|ов|у|ом|е|ы|ам|ами|ах)?|"
         r"тыс\.?|млн\.?|млрд\.?|трлн\.?)(?!\w)")
NUMBER_PART = rf"(?:{DIGITS}{GAP}{SCALE}|(?:{WORDS})(?!\w)|{SCALE})"
COMPOUND_NUMBER = (rf"{NUMBER_PART}(?:{SEP}(?:(?:и{SEP})?{NUMBER_PART}|с{SEP}половиной|целых|десятых|сотых))*"
                   rf"(?:{SEP}{DIGITS})?")
NUMBER = rf"(?:{COMPOUND_NUMBER}|{DIGITS})"
RANGE = rf"(?:(?:от|с){SEP})?{NUMBER}(?:{GAP}(?:[-–—−]|до){GAP}{NUMBER})?"
CURRENCY = (
    r"(?:руб(?:\.|лей|ля|ль)?|р\.|коп(?:\.|еек|ейки|ейка|ейку)?|"
    r"доллар(?:ов|а)?|евро|юан(?:ь|я|ей)|тенге|фунт(?:ов|а)?|"
    r"USD|EUR|RUB|RUR|CNY|KZT|GBP|BYN|₽|\$|€|£|¥)"
)
# Scan numeric runs once, then check the neighbouring currency. Requiring a
# trailing currency inside the repeated number expression would retry every
# suffix of a long number-only transcript (quadratic runtime).
_AMOUNTS = re.compile(rf"(?<![\w.,])(?<!\d:){RANGE}(?:(?!\w)|(?={CURRENCY}(?!\w)))", re.IGNORECASE)
_SUFFIX = re.compile(rf"{GAP}{CURRENCY}(?!\w)", re.IGNORECASE)
_MASKED_SUFFIX = re.compile(rf"{GAP}до{SEP}{re.escape(MARKER)}", re.IGNORECASE)
_PREFIX_AMOUNTS = re.compile(rf"(?<!\w)(?:USD|EUR|RUB|CNY|KZT|GBP|BYN|₽|\$|€|£|¥){GAP}{RANGE}(?!\w|:\d)", re.IGNORECASE)
# Without currency, require both an explicit monetary label and a scale. Bare
# numbers, percentages, dates, headcounts and timecodes are left to the model.
_CONTEXT = re.compile(
    rf"(?P<label>\b(?:бюджет|стоимость|зарплата|оклад|цена|сумма|оплата)"
    rf"(?:{SEP}(?:составит|составляет|равна|равен|будет))?{GAP}[:=—-]?{GAP})"
    rf"(?P<amount>{RANGE})(?![\w.,])", re.IGNORECASE,
)
_HAS_SCALE = re.compile(rf"\b{SCALE}(?!\w)", re.IGNORECASE)


def money_spans(text: str) -> list[tuple[int, int]]:
    """Locate full amounts and ranges in the original text."""
    spans = [match.span() for match in _PREFIX_AMOUNTS.finditer(text)]
    for match in _AMOUNTS.finditer(text):
        suffix = _SUFFIX.match(text, match.end()) or _MASKED_SUFFIX.match(text, match.end())
        if suffix:
            spans.append((match.start(), suffix.end()))
    for match in _CONTEXT.finditer(text):
        if _HAS_SCALE.search(match["amount"]):
            spans.append(match.span("amount"))
    merged = []
    for start, end in sorted(spans):
        if merged and (start <= merged[-1][1] or text[merged[-1][1]:start].strip().casefold() in {"и", "до", "-", "–", "—", "−"}):
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def mask_money(text: str) -> tuple[str, int]:
    """Mask full explicit amounts/ranges, merging overlapping matches."""
    spans = money_spans(text)
    parts, last = [], 0
    for start, end in spans:
        parts.extend((text[last:start], MARKER))
        last = end
    parts.append(text[last:])
    return ''.join(parts), len(spans)
