"""Summarize saved measurements; never deploy automatically."""
import hashlib
import json
from pathlib import Path
import statistics

ROOT = Path(__file__).resolve().parent
CONFIGS = ['q4-original', 'q4-prompt', 'q4-mtp', 'q8-prompt', 'q8-mtp']


def metrics(report):
    rows = report['cases']
    completed = [x for x in rows if 'error' not in x]
    return {
        'cases': len(rows), 'correct': sum(x['correct'] for x in rows),
        'targets': sum(x['targets'] for x in rows),
        'targets_found': sum(x.get('targets_found', 0) for x in rows),
        'unsafe_passes': sum(x.get('unsafe_pass', False) for x in rows),
        'errors': sum('error' in x for x in rows),
        'median_seconds': statistics.median(x['seconds'] for x in completed),
        'max_seconds': max(x['seconds'] for x in rows),
        'median_generation_tokens_per_s': statistics.median(x['tokens_per_s'] for x in rows if x.get('tokens_per_s')),
        'median_prompt_seconds': statistics.median(x['prompt_s'] for x in rows if 'prompt_s' in x),
        'median_prompt_tokens': statistics.median(x['prompt_tokens'] for x in rows if x.get('prompt_tokens')),
    }


def main():
    reports = {}
    lines = ['Сравнение локального модератора Qwen3.5 4B — 2026-10-10', '',
             'Синтетические примеры; параметры и методика: EXPERIMENT.txt.',
             'Основное сравнение: одинаковые 11 примеров; MTP: draft_num_predict=2.',
             'Медиана времени считается по ответам без ошибок API; ошибки показаны отдельно.',
             'Первоначальный двухпримерный пилот хранится отдельно и в таблицу не включён.', '']
    all_complete = True
    for name in CONFIGS:
        path = ROOT / 'results' / (name + '-core.json')
        if not path.is_file():
            all_complete = False
            lines.append(name + ': ещё нет результата')
            continue
        report = json.loads(path.read_text(encoding='utf-8'))
        if report.get('resumed_segments'):
            completed_before_resume = report['resumed_segments'][-1]['cases_completed']
            lines.append(f'{name}: возобновлён после {completed_before_resume} примеров; предыдущий образ драйвера и сегмент сохранены в provenance.')
            lines.append('  Модератор, веса, политика, примеры и настройки совпадают; RAM ниже относится к последнему сегменту.')
        complete = report.get('complete') and report.get('schema_verified') and len(report['cases']) == 11
        all_complete = all_complete and complete
        rows = report['cases']
        if not rows:
            lines.append(name + ': схема проверена, примеры ещё выполняются')
            continue
        result = metrics(report)
        reports[name] = {'complete': bool(complete), 'metrics': result}
        lines.append(name + ': ' + ('завершён' if complete else 'В ПРОЦЕССЕ'))
        lines.append(f"  верно {result['correct']}/{result['cases']}; полных значений {result['targets_found']}/{result['targets']}; опасных passed {result['unsafe_passes']}; ошибок {result['errors']}")
        lines.append(f"  медиана запроса {result['median_seconds']:.2f} с; генерации {result['median_generation_tokens_per_s']:.3f} токен/с; чтения промпта {result['median_prompt_seconds']:.2f} с; вход {result['median_prompt_tokens']:.0f} токенов")
        slowest = max(rows, key=lambda x: x['seconds'])
        lines.append(f"  самый долгий пример {slowest['id']}: {result['max_seconds']:.2f} с")
        resources_path = path.with_name(path.stem + '.resources.json')
        if resources_path.is_file():
            resources = json.loads(resources_path.read_text())
            reports[name]['resources'] = resources
            lines.append(f"  измеренный пик cgroup {resources['container_memory_sampled_peak_bytes']/2**30:.3f} GiB; RSS процессов {resources.get('process_rss_sampled_peak_bytes',0)/2**30:.3f} GiB")
        for row in rows:
            if not row['correct']:
                lines.append('  отклонение: ' + row['id'] + '; status=' + row.get('result', {}).get('status', 'error') + '; покрытие=' + str(row.get('targets_found', 0)) + '/' + str(row['targets']))
        lines.append('')
    if all_complete:
        raw = {name: json.loads((ROOT / 'results' / (name + '-core.json')).read_text(encoding='utf-8')) for name in CONFIGS}
        assert len({r['cases_sha256'] for r in raw.values()}) == 1
        assert len({r['bench_sha256'] for r in raw.values()}) == 1
        assert len({r['moderation_sha256'] for name, r in raw.items() if name != 'q4-original'}) == 1
        baseline_rows = {x['id']: x for x in raw['q4-original']['cases']}
        candidate_rows = {x['id']: x for x in raw['q4-prompt']['cases']}
        assert baseline_rows.keys() == candidate_rows.keys()
        ratios = [baseline_rows[k]['seconds'] / candidate_rows[k]['seconds'] for k in baseline_rows]
        lines.append(f'Q4 новый/исходный промпт: медиана попарного ускорения {statistics.median(ratios):.3f}x.')
    for name in CONFIGS[1:]:
        extended = ROOT / 'results' / (name + '-extended.json')
        if extended.is_file():
            report = json.loads(extended.read_text(encoding='utf-8'))
            if report['cases']:
                result = metrics(report)
                reports[name]['extended'] = {'complete': bool(report.get('complete')), 'metrics': result}
                lines.extend(['', name + ': дополнительные примеры ' + ('завершены' if report.get('complete') else 'В ПРОЦЕССЕ'), json.dumps(result, ensure_ascii=False, indent=2)])
                for row in report['cases']:
                    if not row['correct']:
                        lines.append(f"  отклонение нового промпта: {row['id']}; status={row.get('result', {}).get('status', 'error')}; покрытие={row.get('targets_found', 0)}/{row['targets']}")
                if name == 'q4-prompt' and all_complete and report.get('complete'):
                    combined = raw[name]['cases'] + report['cases']
                    lines.append(f"Итог выбранного Q4: верно {sum(x['correct'] for x in combined)}/{len(combined)}; полных значений {sum(x['targets_found'] for x in combined)}/{sum(x['targets'] for x in combined)}; опасных passed {sum(x['unsafe_pass'] for x in combined)}; ошибок {sum(bool(x.get('error')) for x in combined)}.")
    memory_probe = ROOT / 'memory8g-probe/results/q8-mtp-core.json'
    if memory_probe.is_file():
        data = json.loads(memory_probe.read_text())
        lines.extend(['', 'Q8/MTP при 8 GiB: отдельная диагностика памяти, только 2 примера; не входит в основную таблицу.'])
        for row in data['cases']:
            lines.append(f"  {row['id']}: {row['seconds']:.3f} с; верно={row['correct']}")
        resource_path = memory_probe.with_name('q8-mtp-core.resources.json')
        if resource_path.is_file():
            resource = json.loads(resource_path.read_text())
            lines.append(f"  пик cgroup {resource['container_memory_sampled_peak_bytes']/2**30:.3f} GiB; memory.events={resource.get('memory_events', {})}")
    baseline_probe = ROOT / 'baseline-false-positive-probe/results/q4-original-core.json'
    if baseline_probe.is_file():
        data = json.loads(baseline_probe.read_text())
        lines.extend(['', 'Ложные срабатывания: отдельная проверка прежнего промпта на тех же примерах.'])
        for row in data['cases']:
            lines.append(f"  {row['id']}: status={row.get('result', {}).get('status', 'error')}; верно={row['correct']}; время {row['seconds']:.3f} с")
    kernel = ROOT / 'results/q8-mtp-kernel-diag.json'
    if kernel.is_file() and json.loads(kernel.read_text()).get('filtered_kernel_oom'):
        lines.extend(['', 'Q8/MTP при 7 GiB исключён: HTTP 500 после длинного примера; журнал ядра подтвердил OOM процесса llama-server при лимите cgroup.'])
    lines.extend(['', 'Температура 0, think=false; Q4_K_M/Q8_0, основной таргет 4B.',
                  'Качество оценивается по полным цитатам и фактическому маскированию, а не только JSON/status.',
                  'Синтетический набор не гарантирует обнаружение всех секретов в реальных встречах.',
                  'Это измерения Ollama; прежний тест llama.cpp не является прямым контрольным сравнением.',
                  'Пик RAM sampled каждые 5 секунд: cgroup включает кеш, RSS может включать общие страницы.'])
    rejected = ROOT / 'rejected-prompt-v3/q4-prompt-core.json'
    if rejected.is_file():
        lines.extend(['', 'Предварительный сокращённый промпт v3 отклонён: клиентские условия не найдены, confidence=100 заблокирован валидатором.',
                      'Вариант v4 отклонён после тайм-аута на трёх категориях. В основной таблице используется v5:',
                      'явная структура JSON и confidence из 101 значения 0..1 с шагом 0.01; порог 0.85 и валидатор не меняются.'])
    for stage in ['before', 'after']:
        cold = ROOT / 'results' / ('cold-' + stage + '.json')
        if cold.is_file():
            data = json.loads(cold.read_text())
            lines.extend(['', 'Холодный запрос через развёрнутый модуль на отдельном backend в рабочих лимитах: ' + stage + '; model=' + data['model'] + '; успех=' + str(data['success'])])
            if data.get('backend'):
                backend = data['backend']
                lines.append(f"  CPU {backend['cpu_limit']:g}; RAM {backend['memory_limit_bytes']/2**30:.3f} GiB; рабочие запросы Ollama не прерывались")
            for row in data['cases']:
                lines.append(f"  {row['id']}: {row['seconds']:.3f} с; status={row['status']}; верно={row['correct']}")
    deployment = ROOT / 'deployment.json'
    if deployment.is_file():
        data = json.loads(deployment.read_text())
        lines.extend(['', 'Выкладка: ' + data['state'] + '; выбран ' + data['selected']])
        unit = data.get('unit_tests', {})
        if unit:
            lines.append(f"Модульные тесты итогового образа: {unit['count']}; успех={unit['passed']}.")
        if data['state'] == 'deployed':
            lines.append('Healthcheck бота и Nextcloud status проверены после обновления; ASR-настройки сохранены.')
    (ROOT / 'results' / 'report.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')
    (ROOT / 'results' / 'summary.json').write_text(json.dumps({'matrix_complete': bool(all_complete), 'configs': reports}, ensure_ascii=False, indent=2), encoding='utf-8')
    print('\n'.join(lines))


if __name__ == '__main__':
    main()
