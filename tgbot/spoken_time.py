"""Explicit Russian times in dictated tasks, events and transcripts."""
import re

HOURS = ('ноль один два три четыре пять шесть семь восемь девять десять одиннадцать двенадцать '
         'тринадцать четырнадцать пятнадцать шестнадцать семнадцать восемнадцать девятнадцать двадцать').split()
GENITIVE = ('нуля одного двух трех четырех пяти шести семи восьми девяти десяти одиннадцати двенадцати '
            'тринадцати четырнадцати пятнадцати шестнадцати семнадцати восемнадцати девятнадцати двадцати').split()
HOUR = r'(?:\d{1,2}|(?:двадцать|двадцати) (?:один|два|три|одного|двух|трех)|' + '|'.join(HOURS + GENITIVE) + r')'
DAYPART = r'(?:утра|дня|вечера|ночи|утром|днем|вечером|ночью)'
CLOCK = rf'(?:\d{{1,2}}:\d{{2}}(?:\s+{DAYPART})?|{HOUR}(?:\s+час(?:ов|а)?(?:\s+{DAYPART})?|\s+{DAYPART}))'
CLOCK_RE = re.compile(r'(?<![\w:])' + CLOCK + r'(?![\w:])', re.I)


def normalize_clock(value):
    text = value.casefold().replace('ё', 'е')
    part = re.search(r'\s+(' + DAYPART + r')$', text)
    if part:
        text = text[:part.start()]
    text = re.sub(r'\s+час(?:ов|а)?$', '', text)
    minute = 0
    if ':' in text:
        hour, minute = map(int, text.split(':'))
    elif text.isdigit():
        hour = int(text)
    else:
        words = text.split()
        last = words[-1]
        hour = (20 if len(words) > 1 else 0) + (HOURS.index(last) if last in HOURS else GENITIVE.index(last))
    if part:
        name = part[1]
        if name in {'дня', 'днем', 'вечера', 'вечером'} and 1 <= hour < 12:
            hour += 12
        elif name in {'ночи', 'ночью', 'утра', 'утром'} and hour == 12:
            hour = 0
        if (name in {'дня', 'днем', 'вечера', 'вечером'} and hour < 12
                or name in {'утра', 'утром', 'ночи', 'ночью'} and hour >= 12):
            raise ValueError('Время и часть суток противоречат друг другу.')
    if not 0 <= hour < 24 or not 0 <= minute < 60:
        raise ValueError('Неверное время суток.')
    return f'{hour:02d}:{minute:02d}'


def clock_spans(text):
    for match in CLOCK_RE.finditer(text.replace('ё', 'е').replace('Ё', 'Е')):
        try:
            normalize_clock(match[0])
        except ValueError:
            continue
        yield match.span()
