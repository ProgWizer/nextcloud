import hashlib,json,subprocess,tarfile
from pathlib import Path
root=Path(__file__).resolve().parents[1]/'parakeet-integration'
baseline=json.loads((Path(__file__).parent/'baseline.json').read_text())
diff=[]
for name,digest in baseline.items():
    try:
        original=subprocess.check_output(['git','show','HEAD:'+name],cwd=root)
    except subprocess.CalledProcessError:
        original=b''
    if hashlib.sha256(original).hexdigest()!=digest:
        diff.append(name)
print('SERVER_DIFFERS_FROM_MAIN',diff)
if diff:
    raise SystemExit(1)
for name in ['AGENTS.md','README.md','tgbot/AGENTS.md','tgbot/README.md']:
    path=root/name
    text=path.read_text(encoding='utf-8')
    text=text.replace('через faster-whisper','через Parakeet TDT 0.6B v3 (ONNX int8)')
    text=text.replace('Локальный Whisper транскрибирует русскую речь.', 'Локальный Parakeet TDT 0.6B v3 транскрибирует речь; русский поддерживается автоматически.')
    text=text.replace('Whisper локально готовит', 'Parakeet локально готовит')
    text=text.replace('загрузка Whisper','загрузка Parakeet')
    text=text.replace('Whisper выгружается','ASR выгружается').replace('Whisper ограничен','Parakeet ограничен')
    text=text.replace('`WHISPER_CPU_THREADS`','`ASR_CPU_THREADS`')
    text=text.replace('Whisper turbo / beam=1 / batch=4','Parakeet TDT 0.6B v3 / ONNX int8 / VAD до 25 с / batch=1')
    path.write_text(text,encoding='utf-8',newline='\n')
details='''

## ASR Parakeet TDT 0.6B v3 — 2026-10-10

Текущая модель распознавания — [NVIDIA Parakeet TDT 0.6B v3](https://huggingface.co/nvidia/parakeet-tdt-0.6b-v3), локальный ONNX int8 через onnx-asr 0.12.0 / ONNX Runtime 1.30.0. Используется [ONNX-конверсия istupakov](https://huggingface.co/istupakov/parakeet-tdt-0.6b-v3-onnx), закреплённая ревизия и SHA256 всех весов в `tgbot/asr_models.py`. Исходная модель NVIDIA распространяется по CC BY 4.0; int8 — преобразование оригинальных весов. Русский входит в поддерживаемые языки, выбор языка автоматический. Модель не возвращает уверенность определения языка; в Markdown процент не выдумывается.

Аудио и видео декодируются ffmpeg в временный mono 16 kHz PCM WAV. Silero VAD ограничивает речевые фрагменты 25 секундами; batch=1. Таймкоды возвращаются относительно исходной записи, проверяются границы и порядок. Декодированный файл удаляется и при сбое. Обработка последовательная, ASR освобождает RAM до Qwen. Логи содержат только модель, длительности, число фрагментов и RTF.

Переменные: `ASR_MODEL` (только `nemo-parakeet-tdt-0.6b-v3`), `ASR_MODEL_DIR` (`/asr-models`), `ASR_CPU_THREADS` (1), `ASR_MAX_SPEECH_SECONDS` (1–25, по умолчанию 25), `ASR_VAD_MIN_SILENCE_MS` (500). Старые `WHISPER_*` больше не используются; секретный `.env` менять для перехода не требуется. Весам отведён отдельный volume `parakeet_models`; прежний `whisper_models` сохраняется для возврата. `review_state`, исходные записи и файлы Nextcloud сохраняются.

`bash scripts/deploy.sh bot` проверяет Compose, собирает образ, заранее скачивает и проверяет только публичные веса (`preload_asr.py`), затем обновляет только tgbot с `--no-deps` и ждёт healthcheck. При сбое загрузки работающий бот не перезапускается. Inference использует offline resolver и `HF_HUB_OFFLINE=1`; никакого сетевого ASR или Whisper fallback. Healthcheck дополнительно проверяет наличие весов. Для запуска вручную сначала выполните из tgbot `docker compose build tgbot`, затем `docker compose run --rm --no-deps -e HF_HUB_OFFLINE=0 --entrypoint python tgbot preload_asr.py`, после этого `docker compose up -d --no-deps tgbot`.

На разрешённой владельцем записи 8:14 в изолированных условиях (1 CPU, int8, 4 GiB) Parakeet: 125,1 с, peak RSS 1,56 GiB; Whisper turbo: 595,8 с, 2,82 GiB. Ускорение 4,76 раза относится к этим условиям. Русская речь и таймкоды подтверждены, но расхождение текстов не является оценкой WER без ручного эталона. Тесты приложения используют только синтетические данные и имитацию модели: `python -m unittest discover -p 'test_*.py' -v`. Задержка Qwen относится к отдельному этапу.
'''
for name in ['AGENTS.md','README.md','tgbot/AGENTS.md','tgbot/README.md']:
    path=root/name
    with path.open('a',encoding='utf-8',newline='\n') as stream:
        stream.write(details if name=='tgbot/README.md' else '\n\nТекущий ASR с 2026-10-10 — Parakeet TDT 0.6B v3, локальный ONNX int8 с Silero VAD до 25 с и batch=1; прежние упоминания Whisper описывают историю. Загрузка весов и команды обслуживания приведены в [tgbot/README.md]('+('README.md' if name=='tgbot/AGENTS.md' else 'tgbot/README.md')+'). `ASR_CPU_THREADS` по умолчанию 1, `ASR_MODEL_DIR=/asr-models`, отдельный volume `parakeet_models`. Перед запуском выполняется `preload_asr.py`; inference offline, healthcheck проверяет веса. Состояние, оригиналы и прежний Whisper volume сохранять, модератор и его эксперименты не менять.\n')
with tarfile.open(Path(__file__).parent/'candidate.tar.gz','w:gz') as archive:
    for file in (root/'tgbot').iterdir():
        if file.is_file() and (file.suffix=='.py' or file.name in ['Dockerfile','requirements.txt','.dockerignore']):
            archive.add(file,arcname='tgbot/'+file.name)
print('CANDIDATE_PACKAGED')
