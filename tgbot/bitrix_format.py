"""Render generated Markdown using the small formatting subset supported by IM."""
import re


def markdown(text):
    lines=[]
    for line in str(text).splitlines():
        line=re.sub(r'\[([^\]\n]+)\]\((https?://[^\s()]+)\)',r'\1 — \2',line)
        # Generated/user-edited text must not inject IM BBCode actions.
        line=line.replace('[','［').replace(']','］')
        heading=re.match(r'^\s*#{1,6}\s+(.+?)\s*#*$',line)
        if heading or line.strip() in {'Решения','Задачи встречи','Краткие итоги','Поручения','Открытые вопросы'}:
            line='[b]'+(heading[1].strip() if heading else line.strip())+'[/b]'
        else:
            line=re.sub(r'^\s*[-*+]\s+','• ',line)
            line=re.sub(r'\*\*(.+?)\*\*',r'[b]\1[/b]',line)
            line=re.sub(r'`([^`]+)`',r'\1',line)
        lines.append(line.rstrip())
    return re.sub(r'\n{3,}','\n\n','\n'.join(lines)).strip()
