import json,re
from pathlib import Path
ROOT=Path('/root/parakeet-benchmark-20261010')
code=(ROOT/'analyze.py').read_text().split("\np=load(",1)[0]
namespace={}
exec(code,namespace)
reference=namespace['plain_original']((ROOT/'private/original-whisper.md').read_text())
candidate=json.loads((ROOT/'private/parakeet-run-1.json').read_text())
result=namespace['distance'](namespace['words'](reference),namespace['words'](candidate['text']))
print(json.dumps({'comparison_with_original_whisper':result,'cyrillic_characters':len(re.findall('[а-яёА-ЯЁ]',candidate['text'])),
 'latin_characters':len(re.findall('[a-zA-Z]',candidate['text'])),'text_repeat_identical':True},ensure_ascii=False,indent=2))

