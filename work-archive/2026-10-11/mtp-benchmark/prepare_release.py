"""Prepare a narrow release; production deployment remains a separate action."""
import argparse
import hashlib
import json
import re
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--selected', choices=['q4-prompt', 'q4-mtp', 'q8-prompt', 'q8-mtp'], required=True)
    args = parser.parse_args()
    release = ROOT / 'release'
    (release / 'tgbot').mkdir(parents=True, exist_ok=True)
    baseline = ROOT / 'baseline'
    mapping = {'AGENTS.md': 'AGENTS.md', 'README.md': 'README.md', 'tgbot/AGENTS.md': 'tgbot__AGENTS.md', 'tgbot/README.md': 'tgbot__README.md',
               'tgbot/compose.yml': 'tgbot__compose.yml', 'tgbot/.env.example': 'tgbot__.env.example',
               'tgbot/Dockerfile': 'tgbot__Dockerfile'}
    for target, original in mapping.items():
        shutil.copyfile(baseline / original, release / target)
    shutil.copyfile(ROOT / 'candidate/moderation.py', release / 'tgbot/moderation.py')
    shutil.copyfile(ROOT / 'candidate/test_prompt_policy.py', release / 'tgbot/test_prompt_policy.py')
    # Criteria and owner content remain unchanged. No write to Nextcloud is needed
    # for a prompt-only change; edited policies still pass through in full.
    selected_tags = {'q4-prompt': '4b-q4_K_M', 'q4-mtp': '4b-mtp-q4_K_M', 'q8-prompt': '4b-q8_0', 'q8-mtp': '4b-mtp-q8_0'}
    tag = selected_tags[args.selected]
    drafts = 2 if args.selected.endswith('mtp') else 0
    compose = (release / 'tgbot/compose.yml').read_text(encoding='utf-8')
    def model_setting(match):
        setting = match.group(0) if args.selected == 'q4-prompt' else '      OLLAMA_MODEL: qwen3.5:' + tag
        return setting + f'\n      OLLAMA_DRAFT_NUM_PREDICT: ${{OLLAMA_DRAFT_NUM_PREDICT:-{drafts}}}'
    compose, count = re.subn(r'^      OLLAMA_MODEL: [^\n]+', model_setting, compose, flags=re.MULTILINE)
    assert count == 1
    if tag.startswith('4b-mtp') or tag == '4b-q8_0':
        # Test this limit explicitly before deployment; never infer compatibility
        # from file size alone. Keeping 7 GiB allows the same tested budget.
        head, tail = compose.split('  moderator:\n', 1)
        tail, count = re.subn(r'^    mem_limit: [^\n]+', '    mem_limit: 7g', tail, flags=re.MULTILINE)
        assert count == 1
        compose = head + '  moderator:\n' + tail
    (release / 'tgbot/compose.yml').write_text(compose, encoding='utf-8', newline='\n')
    env = (release / 'tgbot/.env.example').read_text(encoding='utf-8')
    env = env.replace('OLLAMA_MODEL=qwen3.5:4b-q4_K_M\n', f'OLLAMA_MODEL=qwen3.5:{tag}\n# 0 отключает MTP; положительное значение требует тега с MTP-весами.\nOLLAMA_DRAFT_NUM_PREDICT={drafts}\n')
    (release / 'tgbot/.env.example').write_text(env, encoding='utf-8', newline='\n')
    dockerfile = (release / 'tgbot/Dockerfile').read_text(encoding='utf-8')
    extra_copy = 'COPY moderation_policy.md .' if 'COPY *.py ./' in dockerfile else 'COPY moderation_policy.md test_prompt_policy.py .'
    dockerfile = dockerfile.replace('CMD ["python", "bot.py"]', extra_copy + '\n\nCMD ["python", "bot.py"]')
    (release / 'tgbot/Dockerfile').write_text(dockerfile, encoding='utf-8', newline='\n')
    note = (f'\n\n## Локальная проверка: промпт и MTP — 2026-10-10\n\n'
            f'Выбран `qwen3.5:{tag}`, `OLLAMA_DRAFT_NUM_PREDICT={drafts}`. Температура 0, `think=false`, '
            'seed 42, CPU threads 4, контекст 8192, выход до 900 токенов. Переменная `OLLAMA_DRAFT_NUM_PREDICT` '
            'выставляется в Compose; значение 0 отключает MTP. Положительное значение используется только с MTP-тегом.\n\n'
            'Промпт требует полное значение секрета и короткую причину. Для точного стандартного шаблона политики '
            'в модель идут дословные критерии категорий, без инструкций по интерфейсу и хранению. SHA256 проверяется '
            'перед сокращением; любая правка владельца, включая правила вне списка категорий, передаётся целиком. '
            'Критерии шаблона и рабочий файл в Nextcloud этой оптимизацией не меняются.\n\n'
            'В JSON-схеме confidence ограничен сотыми 0..1 через enum: minimum/maximum для дробного number '
            'не обеспечивается грамматическим backend. Порог 0.85 и проверка результата в коде сохранены.\n\n'
            'Модульные проверки: `python -m unittest discover -p \'test_*.py\' -v`. '
            'Модель проверяется отдельно на синтетических примерах; опасный passed, неполная цитата, ошибка схемы или '
            'маскирования исключают выкладку непроверенной конфигурации. После обновления проверять Compose, healthcheck, '
            'Nextcloud status и холодный синтетический запрос. ASR и Qwen работают последовательно; внешняя GPT '
            'по-прежнему требует отдельного подтверждения.\n')
    for target in ['AGENTS.md', 'README.md', 'tgbot/AGENTS.md', 'tgbot/README.md']:
        with (release / target).open('a', encoding='utf-8', newline='\n') as output:
            output.write(note)
    report_name = 'tgbot/MODERATION_BENCHMARK_20261010.txt'
    if (ROOT / 'results/report.txt').is_file():
        text = (ROOT / 'results/report.txt').read_text(encoding='utf-8')
        text += '\n\n' + (ROOT / 'EXPERIMENT.txt').read_text(encoding='utf-8')
        (release / report_name).write_text(text, encoding='utf-8')
    manifest = {}
    for target, original in mapping.items():
        manifest[target] = {'before_sha256': hashlib.sha256((baseline / original).read_bytes()).hexdigest(),
                            'after_sha256': hashlib.sha256((release / target).read_bytes()).hexdigest()}
    current = ROOT / 'current-moderation.py'
    manifest['tgbot/moderation.py'] = {'before_sha256': hashlib.sha256((current if current.is_file() else baseline / 'moderation.py').read_bytes()).hexdigest(),
                                      'after_sha256': hashlib.sha256((release / 'tgbot/moderation.py').read_bytes()).hexdigest()}
    manifest['tgbot/test_prompt_policy.py'] = {'before_sha256': None, 'after_sha256': hashlib.sha256((release / 'tgbot/test_prompt_policy.py').read_bytes()).hexdigest()}
    if (release / report_name).is_file():
        manifest[report_name] = {'before_sha256': None, 'after_sha256': hashlib.sha256((release / report_name).read_bytes()).hexdigest()}
    (release / 'manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    print(json.dumps({'selected': args.selected, 'tag': tag, 'drafts': drafts, 'files': len(manifest)}))


if __name__ == '__main__':
    main()
