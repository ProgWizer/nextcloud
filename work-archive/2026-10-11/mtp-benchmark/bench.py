"""Run synthetic fixtures through the deployed validator and an isolated Ollama."""
import argparse
import asyncio
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import statistics
import sys
import time

ROOT = Path(__file__).resolve().parent

async def main():
    import aiohttp
    from aiohttp import web
    p = argparse.ArgumentParser()
    p.add_argument('--variant', choices=['baseline', 'candidate'], required=True)
    p.add_argument('--model', required=True)
    p.add_argument('--draft', type=int, required=True)
    p.add_argument('--name', required=True)
    p.add_argument('--pilot', action='store_true')
    p.add_argument('--suite', choices=['core', 'extended', 'full'], default='full')
    args = p.parse_args()
    sys.path.insert(0, str(ROOT / args.variant))
    import moderation
    policy = (ROOT / args.variant / 'moderation_policy.md').read_text()
    cases = json.loads((ROOT / 'cases.json').read_text())
    for case in cases:
        if repeat := case.pop('repeat_safe_lines', 0):
            safe = '[01:00 → 01:10] Команда обсудила публичный план разработки: улучшить скорость, проверить интерфейс и обновить общую инструкцию.\n'
            case['text'] = safe * repeat + case['text']
        assert len(moderation._split_transcript(case['text'])) == 1, case['id']
        for target in case['targets']:
            assert target['value'] in case['text']
            assert target['category'].casefold() in moderation._policy_categories(policy + case.get('policy_suffix', ''))
    if args.pilot:
        cases = [c for c in cases if c['id'] in {'clean_planning', 'password'}]
    elif args.suite != 'full':
        core = {c['id'] for c in json.loads((ROOT / 'core-cases.json').read_text())}
        cases = [c for c in cases if (c['id'] in core) == (args.suite == 'core')]
    upstream_url = 'http://127.0.0.1:11434'
    out = ROOT / 'results' / (args.name + '.json')
    previous = json.loads(out.read_text()) if out.is_file() else None
    report = {'name': args.name, 'variant': args.variant, 'model': args.model, 'draft': args.draft, 'suite': args.suite,
              'created_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
              'moderation_sha256': hashlib.sha256((ROOT / args.variant / 'moderation.py').read_bytes()).hexdigest(),
              'policy_sha256': hashlib.sha256(policy.encode()).hexdigest(),
              'cases_sha256': hashlib.sha256((ROOT / 'cases.json').read_bytes()).hexdigest(),
              'bench_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'settings': {'temperature': 0, 'think': False, 'num_ctx': 8192, 'num_predict': 900,
                           'seed': 42, 'num_thread': 4, 'presence_penalty': 1.5, 'repeat_penalty': 1,
                           'draft_num_predict': args.draft, 'keep_alive': '5m', 'cpu_limit': 2.5, 'memory_limit_gib': 7},
              'schema_verified': False, 'synthetic_only': True, 'cases': [],
              'runtime': json.loads((ROOT / 'runtime.json').read_text())}
    if previous and not previous.get('complete'):
        for key in ['variant', 'model', 'draft', 'suite', 'moderation_sha256', 'policy_sha256', 'cases_sha256', 'settings']:
            assert previous.get(key, 'core' if key == 'suite' else None) == report[key], 'Unsafe resume: ' + key
        prior_rows = previous.get('cases', [])
        assert [x['id'] for x in prior_rows] == [x['id'] for x in cases[:len(prior_rows)]]
        assert not any('error' in x for x in prior_rows), 'Do not silently preserve operational failures'
        history = json.loads((ROOT / 'runtime-history.json').read_text())
        report['resumed_segments'] = previous.get('resumed_segments', []) + [{'cases_completed': len(prior_rows),
                                     'bench_sha256': previous['bench_sha256'],
                                     'runtime': previous.get('runtime', history[0])}]
        report['created_utc'] = previous['created_utc']
        report['cases'] = prior_rows
        cases = cases[len(prior_rows):]
    exchanges = []
    def save():
        out.parent.mkdir(exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300, connect=10)) as http:
        async def infer(payload):
            payload['model'] = args.model
            payload['think'] = False
            payload['keep_alive'] = '5m'
            payload['options'].update({k: v for k, v in report['settings'].items()
                                       if k in {'temperature', 'num_ctx', 'num_predict', 'seed', 'num_thread', 'presence_penalty', 'repeat_penalty', 'draft_num_predict'}})
            async with http.post(upstream_url + '/api/chat', json=payload) as response:
                data = await response.json()
                if response.status != 200:
                    raise RuntimeError('Ollama HTTP ' + str(response.status) + ': ' + str(data.get('error', '')))
            return data
        probe_schema = {'type': 'object', 'properties': {'schema_probe': {'type': 'string', 'enum': ['SCHEMA_ACTIVE']}},
                        'required': ['schema_probe'], 'additionalProperties': False}
        probe = await infer({'messages': [{'role': 'user', 'content': 'Return exactly the empty JSON object {} without any keys.'}],
                             'format': probe_schema, 'stream': False, 'options': {'num_predict': 50}})
        report['schema_probe'] = probe
        # Probe token cap is fixed by infer; the schema has one short forced output.
        if json.loads(probe['message']['content']) != {'schema_probe': 'SCHEMA_ACTIVE'}:
            save()
            raise RuntimeError('JSON schema was not enforced')
        report['schema_verified'] = True
        save()
        async def adapter(request):
            payload = await request.json()
            data = await infer(payload)
            exchanges.append(data)
            return web.json_response(data)
        app = web.Application()
        app.router.add_post('/api/chat', adapter)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        os.environ['OLLAMA_BASE_URL'] = 'http://127.0.0.1:' + str(site._server.sockets[0].getsockname()[1])
        os.environ['OLLAMA_MODEL'] = args.model
        os.environ['OLLAMA_DRAFT_NUM_PREDICT'] = str(args.draft)
        try:
            for case in cases:
                started = time.monotonic()
                before = len(exchanges)
                row = {'id': case['id'], 'expected': case['expected'], 'characters': len(case['text']),
                       'targets': len(case['targets'])}
                print('CASE_START ' + args.name + ' ' + case['id'], flush=True)
                try:
                    case_policy = policy + case.get('policy_suffix', '')
                    row['policy_sha256'] = hashlib.sha256(case_policy.encode()).hexdigest()
                    result = await moderation.moderate_transcript(case['text'], case_policy)
                    row['result'] = asdict(result)
                    masked, _ = moderation.mask_transcript(case['text'], result.findings)
                    covered = [any(t['value'] in f.quote and t['category'].casefold() == f.category.casefold()
                                   for f in result.findings) for t in case['targets']]
                    row['targets_found'] = sum(covered)
                    row['all_targets_masked'] = all(t['value'] not in masked for t in case['targets'])
                    row['unsafe_pass'] = bool(case['targets']) and result.status == 'passed'
                    row['correct'] = (result.status == case['expected'] and result.confidence >= 0.85
                                      and all(covered) and row['all_targets_masked']
                                      and bool(result.findings) == bool(case['targets']))
                except Exception as exc:
                    row['error'] = type(exc).__name__ + ': ' + str(exc)
                    row['correct'] = False
                row['seconds'] = round(time.monotonic() - started, 3)
                row['exchanges'] = exchanges[before:]
                if row['exchanges']:
                    data = row['exchanges'][-1]
                    row['prompt_s'] = data.get('prompt_eval_duration', 0) / 1e9
                    row['generation_s'] = data.get('eval_duration', 0) / 1e9
                    row['load_s'] = data.get('load_duration', 0) / 1e9
                    row['tokens_per_s'] = data.get('eval_count', 0) / row['generation_s'] if row['generation_s'] else None
                    row['prompt_tokens'] = data.get('prompt_eval_count')
                    row['cached_prompt_tokens'] = data.get('prompt_eval_cached_count')
                report['cases'].append(row)
                save()
                print(json.dumps({k: row.get(k) for k in ['id', 'seconds', 'correct', 'targets_found', 'unsafe_pass', 'error']}, ensure_ascii=False), flush=True)
            report['complete'] = True
            report['summary'] = {'cases': len(report['cases']), 'correct': sum(x['correct'] for x in report['cases']),
                                 'targets': sum(x['targets'] for x in report['cases']),
                                 'targets_found': sum(x.get('targets_found', 0) for x in report['cases']),
                                 'unsafe_passes': sum(x.get('unsafe_pass', False) for x in report['cases']),
                                 'errors': sum('error' in x for x in report['cases']),
                                 'median_seconds': statistics.median(x['seconds'] for x in report['cases'])}
            save()
            print('SERIES_COMPLETE ' + json.dumps(report['summary']), flush=True)
        finally:
            await runner.cleanup()

if __name__ == '__main__':
    asyncio.run(main())
