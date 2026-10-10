"""Compute comparison metrics without exporting the owner's meeting text."""
import array,datetime,json,re,statistics
from pathlib import Path
ROOT=Path('/root/parakeet-benchmark-20261010')
def load(path): return json.loads((ROOT/path).read_text())
def words(text): return re.findall(r'[а-яa-z0-9]+',text.lower().replace('ё','е'))
def distance(ref,hyp):
    rows=[array.array('H',range(len(hyp)+1))]
    for i,x in enumerate(ref,1):
        row=array.array('H',[i])
        prev=rows[-1]
        for j,y in enumerate(hyp,1):
            row.append(min(prev[j]+1,row[j-1]+1,prev[j-1]+(x!=y)))
        rows.append(row)
    i,j=len(ref),len(hyp)
    counts={'substitutions':0,'deletions':0,'insertions':0,'matched':0}
    while i or j:
        if i and j and ref[i-1]==hyp[j-1] and rows[i][j]==rows[i-1][j-1]:
            i-=1;j-=1;counts['matched']+=1
        elif i and j and rows[i][j]==rows[i-1][j-1]+1:
            i-=1;j-=1;counts['substitutions']+=1
        elif i and rows[i][j]==rows[i-1][j]+1:
            i-=1;counts['deletions']+=1
        else:
            j-=1;counts['insertions']+=1
    return {'reference_words':len(ref),'hypothesis_words':len(hyp),'edit_count':rows[-1][-1],
            'disagreement_rate':rows[-1][-1]/len(ref) if ref else None,**counts}
def plain_original(text):
    return ' '.join(re.sub(r'^- \*\*.*?\*\*\s*','',line) for line in text.splitlines() if line.startswith('- **'))
p=load('results/parakeet.json')
w=load('results/whisper.json')
assert p['complete'] and w['complete']
pr=load('private/parakeet-run-1.json')
wr=load('private/whisper-run-1.json')
original=plain_original((ROOT/'private/original-whisper.md').read_text())
summary={'created_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'source':load('source.json'),
    'conditions':load('configuration.json'),'model_manifest':load('model-manifest.json'),
    'parakeet':p,'whisper':w,'parakeet_mean_seconds':statistics.mean(r['seconds'] for r in p['runs']),
    'speedup_vs_repeated_whisper':w['runs'][0]['seconds']/statistics.mean(r['seconds'] for r in p['runs']),
    'quality_reference':'Whisper output is a comparison baseline, not a human ground truth',
    'normalization':'lowercase, punctuation removed, ё -> е; number spellings are not normalized',
    'text_disagreement':distance(words(wr['text']),words(pr['text'])),
    'whisper_repeat_vs_original':distance(words(original),words(wr['text'])),
    'parakeet_repeat_identical':len({r['text_sha256'] for r in p['runs']})==1,
    'language_check':{'parakeet_cyrillic_characters':len(re.findall('[а-яёА-ЯЁ]',pr['text'])),
        'parakeet_latin_characters':len(re.findall('[a-zA-Z]',pr['text']))},
    'time_windows':[]}
for start in range(0,int(summary['source']['duration'])+1,30):
    end=start+30
    def select(result):
        return ' '.join(r['text'] for r in result['segments'] if start <= (r['start']+r['end'])/2 < end)
    ref,hyp=words(select(wr)),words(select(pr))
    summary['time_windows'].append({'start':start,'end':min(end,summary['source']['duration']),**distance(ref,hyp)})
for model in ['parakeet','whisper']:
    resource=load('results/resources-'+model+'.json')
    summary[model]['host_load_average']=statistics.mean(x['host_load'][0] for x in resource) if resource else None
(ROOT/'results/summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2))
def timestamp(value):
    minutes,seconds=divmod(value,60)
    return f'{int(minutes):02d}:{seconds:05.2f}'
for model,result in [('parakeet',pr),('whisper',wr)]:
    content=['# Результат тестового распознавания','','Модель: '+model,'']
    content += [f"- **{timestamp(r['start'])}–{timestamp(r['end'])}** {r['text']}" for r in result['segments']]
    (ROOT/'private'/f'{model}-transcript.md').write_text('\n'.join(content)+'\n')
report=[
    'Тест Parakeet TDT 0.6B v3 против Whisper turbo — 10 октября 2026',
    'Исходная запись: последняя встреча, 493.6335 секунды. Использование разрешено владельцем.',
    'Запуск на сервере: 1 CPU, лимит RAM 4 GiB, сеть отключена на время распознавания.',
    'На сервере параллельно работает отдельный эксперимент с языковой моделью.',
    'Время загрузки и разогрева указано отдельно от времени полного распознавания.',
    '',
]
for key in ['parakeet','whisper']:
    value=summary[key]
    report += [key, 'Параметры: '+json.dumps(value['settings'],ensure_ascii=False),
        f"Загрузка модели: {value['load_seconds']:.2f} с; разогрев: {value['warm_seconds']:.2f} с"]
    for r in value['runs']:
        report += [f"Прогон {r['run']}: {r['seconds']:.2f} с; скорость {r['speed_times_realtime']:.2f}x реального времени; peak RSS {r['peak_rss_mib']:.1f} MiB; сегментов {r['segments']}; ошибок таймкодов {len(r['timestamp_errors'])}"]
    report += [f"Средняя load average хоста (включает тест): {value['host_load_average']:.2f}",'']
report += [
    f"Ускорение Parakeet относительно повторного запуска Whisper: {summary['speedup_vs_repeated_whisper']:.2f}x",
    f"Совпадение текста двух прогонов Parakeet: {summary['parakeet_repeat_identical']}",
    '',
    'Сравнение текста: '+json.dumps(summary['text_disagreement'],ensure_ascii=False),
    'Это расхождения относительно Whisper, а не измеренная доля ошибок Parakeet.',
    'Для вывода о точности нужен вручную проверенный эталон. Регистр и пунктуация исключены, формы записи чисел не нормализованы.',
    'Проверка таймкодов подтверждает порядок и границы; точность привязки слов к аудио вручную не оценивалась.',
    'Сравнение повторного Whisper с прежней расшифровкой: '+json.dumps(summary['whisper_repeat_vs_original'],ensure_ascii=False),
    'Тексты и исходная запись остаются в закрытой папке эксперимента на сервере.',
    'Рабочая конфигурация бота не менялась.',
    'Исходная модель NVIDIA: https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3',
    'Использованный ONNX-экспорт: https://huggingface.co/istupakov/parakeet-tdt-0.6b-v3-onnx',
]
(ROOT/'results/report.txt').write_text('\n'.join(report)+'\n',encoding='utf-8')
print(json.dumps({'complete':True,'parakeet_seconds':summary['parakeet_mean_seconds'],'whisper_seconds':w['runs'][0]['seconds'],
    'speedup':summary['speedup_vs_repeated_whisper'],'disagreement':summary['text_disagreement'],'repeat_identical':summary['parakeet_repeat_identical']},ensure_ascii=False,indent=2))

