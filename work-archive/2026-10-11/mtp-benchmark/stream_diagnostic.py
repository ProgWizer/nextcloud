"""Capture only the prefix of one synthetic response, outside the benchmark."""
import asyncio
import json
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'candidate'))
import moderation


async def main():
    import aiohttp
    case = json.loads((ROOT / 'cases.json').read_text())[0]
    policy = (ROOT / 'candidate/moderation_policy.md').read_text()
    payload = {'model': 'qwen3.5:4b-q4_K_M', 'think': False, 'stream': True,
        'messages': [{'role': 'system', 'content': moderation._system_prompt(policy)},
                     {'role': 'user', 'content': 'Проверь следующий фрагмент транскрипции:\n\n' + case['text']}],
        'format': moderation.OUTPUT_SCHEMA, 'options': {'temperature': 0, 'num_ctx': 8192,
            'num_predict': 120, 'seed': 42, 'num_thread': 4, 'presence_penalty': 1.5,
            'repeat_penalty': 1, 'draft_num_predict': 0}}
    started = time.monotonic()
    report = {'synthetic_only': True, 'case': case['id'], 'content': '', 'chunks': 0}
    output = ROOT / 'results/stream-prefix.json'
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
        async with session.post('http://127.0.0.1:11434/api/chat', json=payload) as response:
            response.raise_for_status()
            async for line in response.content:
                item = json.loads(line)
                report['content'] += item.get('message', {}).get('content', '')
                report['chunks'] += 1
                report['seconds'] = round(time.monotonic() - started, 3)
                report['done'] = item.get('done', False)
                output.write_text(json.dumps(report, ensure_ascii=False, indent=2))
                if len(report['content']) >= 180 or report['done']:
                    break
    print('STREAM_PREFIX_CAPTURED', flush=True)


asyncio.run(main())
