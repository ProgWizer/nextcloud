"""Prepare narrowly scoped source changes and their concurrency guards."""
import hashlib, importlib.util, json, zipfile
from pathlib import Path

workspace=Path(__file__).resolve().parents[1]
root=workspace/'gigaam-integration'
ops=workspace/'gigaam-integration-ops'
before=json.loads((root/'source-manifest.json').read_text())

for name in ['AGENTS.md','README.md','tgbot/AGENTS.md']:
    path=root/name
    text=path.read_text(encoding='utf-8')
    text=text.replace('Parakeet TDT 0.6B v3', 'GigaAM v3 E2E RNNT').replace('отдельный volume `parakeet_models`', 'отдельный volume `gigaam_models`')
    text=text.replace('загрузка Parakeet', 'загрузка GigaAM')
    text=text.replace('Локальный GigaAM v3 E2E RNNT транскрибирует речь; русский поддерживается автоматически.', 'Локальный GigaAM v3 E2E RNNT int8 транскрибирует русскую речь.')
    text=text.replace('локальная русская транскрибация Whisper `large-v3`', 'локальная русская транскрибация GigaAM v3 E2E RNNT int8')
    text=text.replace('Состояние, оригиналы и прежний Whisper volume сохранять', 'Состояние, оригиналы и прежние volumes Parakeet/Whisper сохранять')
    path.write_text(text,encoding='utf-8')

path=root/'tgbot/README.md'
text=path.read_text(encoding='utf-8')
text=text.replace('Parakeet TDT 0.6B v3 (ONNX int8) `large-v3` (CPU `int8`)', 'GigaAM v3 E2E RNNT (ONNX CPU int8)')
text=text.replace('Parakeet локально', 'GigaAM локально').replace('Parakeet ограничен', 'GigaAM ограничен')
text=text.replace('Parakeet TDT 0.6B v3 / ONNX int8', 'GigaAM v3 E2E RNNT / ONNX int8')
marker='## ASR Parakeet TDT 0.6B v3 — 2026-10-10'
if marker not in text:
    marker='## ASR GigaAM v3 E2E RNNT int8 — 2026-10-10'
assert marker in text
text=text.split(marker)[0]+'''## ASR GigaAM v3 E2E RNNT int8 — 2026-10-10

Текущая модель распознавания — [GigaAM v3 E2E RNNT](https://github.com/salute-developers/GigaAM), локальный ONNX int8 через onnx-asr 0.12.0 / ONNX Runtime 1.30.0. Используется [ONNX-конверсия istupakov](https://huggingface.co/istupakov/gigaam-v3-onnx); ревизия и SHA256 всех весов закреплены в `tgbot/asr_models.py`. Модель предназначена для русской речи, поддерживает пунктуацию и оформление чисел. GigaAM и выбранная ONNX-конверсия опубликованы под MIT. Модель не возвращает уверенность определения языка; в Markdown процент не выдумывается.

Аудио/видео декодируется ffmpeg в mono PCM 16 kHz. Silero VAD ограничивает речевой фрагмент 25 секундами, batch=1. Временные файлы удаляются при успехе и ошибке. Исходные таймкоды и проверка их границ сохраняются. ASR работает последовательно и выгружается перед Qwen. Логи содержат модель, потоки, длительность, число сегментов и время обработки, без текста и имён записей.

Переменные: `ASR_MODEL` (только `gigaam-v3-e2e-rnnt`), `ASR_MODEL_DIR` (`/asr-models`), `ASR_CPU_THREADS` (1), `ASR_MAX_SPEECH_SECONDS` (1–25, по умолчанию 25), `ASR_VAD_MIN_SILENCE_MS` (500). Compose закрепляет GigaAM независимо от старого значения модели в `.env`; секретный файл для перехода не меняется. Веса находятся в отдельном volume `gigaam_models`; прежние `parakeet_models` и `whisper_models` сохранены и не используются рабочим ASR. `review_state`, исходные записи и файлы Nextcloud сохраняются.

`bash scripts/deploy.sh bot` проверяет Compose, собирает образ, заранее скачивает и проверяет только публичные веса (`preload_asr.py`), затем обновляет только tgbot с `--no-deps` и ждёт healthcheck. При сбое загрузки работающий бот не перезапускается. Inference использует offline resolver и `HF_HUB_OFFLINE=1`; сетевого ASR или fallback на другие модели нет. Healthcheck проверяет выбранную модель и наличие весов. Вручную из tgbot: `docker compose build tgbot`, `docker compose run --rm --no-deps -e HF_HUB_OFFLINE=0 --entrypoint python tgbot preload_asr.py`, затем `docker compose up -d --no-deps tgbot`.

На разрешённой владельцем записи 8:14 при лимите 1 CPU / 4 GiB GigaAM int8 занял 96,5–108,9 с (среднее 102,7 с), peak RSS 0,56 GiB. Последний сопоставимый запуск Parakeet — 155,5 с и 1,54 GiB; на сервере работали другие задачи, скорость меняется с нагрузкой. На небольшом наборе одного синтетического голоса GigaAM: 1 ошибка на 96 слов чистой речи и 2 на 40 слов с шумом; это не оценка точности любых реальных встреч. Для реальной записи ручного эталона нет. Задержка Qwen относится к отдельному этапу.

Тесты приложения используют синтетические данные и имитацию модели: `python -m unittest discover -p 'test_*.py' -v`. Проверки установленной модели отдельно используют локальные синтетические аудиофайлы без Telegram/Nextcloud публикации и без OpenAI.
'''
path.write_text(text,encoding='utf-8')

# Check that the pinned GigaAM files are exactly those already benchmarked.
spec=importlib.util.spec_from_file_location('release_asr_models',root/'tgbot/asr_models.py')
module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
bench=json.loads((workspace/'gigaam-benchmark/results/model-manifest.json').read_text())
assert module.GIGAAM_REVISION==bench['revision']
for name,(size,digest) in module.MODEL_FILES.items():
    if name.startswith('gigaam/'):
        record=bench['files'][Path(name).name]
        assert (size,digest)==(record['bytes'],record['sha256']),name

after={path.relative_to(root).as_posix():hashlib.sha256(path.read_bytes()).hexdigest() for path in root.rglob('*') if path.is_file() and path.relative_to(root).as_posix()!='source-manifest.json' and '__pycache__' not in path.parts}
manifest={name:{'before':before.get(name),'after':after.get(name)} for name in sorted(before.keys()|after.keys()) if before.get(name)!=after.get(name)}
(ops/'release-manifest.json').write_text(json.dumps(manifest,indent=2),encoding='utf-8')
with zipfile.ZipFile(ops/'release.zip','w',zipfile.ZIP_DEFLATED) as archive:
    for name,record in manifest.items():
        if record['after'] is not None: archive.write(root/name,name)
    archive.writestr('release-manifest.json',json.dumps(manifest,indent=2))
print(json.dumps({'changed':list(manifest),'weights_match_benchmark':True},ensure_ascii=False))
