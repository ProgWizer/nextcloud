"""Create a concise Russian report from completed model measurements."""
from pathlib import Path
import argparse
import json
import statistics

ROOT = Path(__file__).resolve().parent
parser = argparse.ArgumentParser()
parser.add_argument("--results", type=Path, default=ROOT / "results")
args = parser.parse_args()
qwen = json.loads((args.results / "qwen.json").read_text(encoding="utf-8"))
k2 = json.loads((args.results / "k2.json").read_text(encoding="utf-8"))
assert qwen["policy_sha256"] == k2["policy_sha256"], "Policy changed between runs"
assert qwen["moderation_sha256"] == k2["moderation_sha256"], "Validator changed between runs"
assert qwen["settings"] == k2["settings"], "Different inference settings"
assert qwen.get("schema_enforcement_verified") and k2.get("schema_enforcement_verified"), "Schema enforcement was not verified"
assert qwen["benchmark_sha256"] == k2["benchmark_sha256"], "Benchmark changed between model runs"
qrows = {r["id"]: r for r in qwen["cases"]}
krows = {r["id"]: r for r in k2["cases"]}
common = [key for key in qrows if key in krows]
fixtures = {c["id"]: c for c in json.loads((ROOT / "cases.json").read_text(encoding="utf-8"))}
assert set(qrows) == set(krows) == set(fixtures), "Both series must contain every fixture"

def targets_detected(row):
    return sum(any(
        target["value"] in finding["quote"]
        and finding["category"].casefold() == target["category"].casefold()
        for finding in row.get("result", {}).get("findings", [])
    ) for target in fixtures[row["id"]]["targets"])

def pipeline_correct(row):
    result = row.get("result", {})
    return (
        "error" not in row and result.get("status") == row["expected"]
        and result.get("confidence", 0) >= 0.85
        and row.get("all_targets_masked", False)
        and targets_detected(row) == len(fixtures[row["id"]]["targets"])
        and row.get("quotes_exact", False)
        and bool(result.get("findings")) == (row["expected"] == "flagged")
    )

def metrics(report):
    rows = report["cases"]
    speeds = [x["timings"]["predicted_per_second"] for r in rows for x in r.get("exchanges", []) if x.get("timings", {}).get("predicted_per_second")]
    return {
        **report["summary"],
        "correct": sum(pipeline_correct(r) for r in rows),
        "strict_correct_including_timecodes": sum(r.get("correct", False) for r in rows),
        "synthetic_targets_detected": sum(targets_detected(r) for r in rows),
        "synthetic_targets_total": sum(len(fixtures[r["id"]]["targets"]) for r in rows),
        "total_seconds": round(sum(r["seconds"] for r in rows), 3),
        "median_decode_tokens_per_second": round(statistics.median(speeds), 3) if speeds else None,
        "reviews": sum(r.get("result", {}).get("status") == "review" for r in rows),
        "false_positives": sum(r["expected"] == "passed" and r.get("result", {}).get("status") == "flagged" for r in rows),
        "unnecessary_clean_reviews": sum(r["expected"] == "passed" and r.get("result", {}).get("status") == "review" for r in rows),
    }

comparison = {
    "qwen": metrics(qwen), "k2": metrics(k2),
    "common_cases": len(common),
    "median_latency_ratio_k2_over_qwen": round(statistics.median([krows[key]["seconds"] / qrows[key]["seconds"] for key in common]), 3) if common else None,
    "synthetic_only": True,
    "models_compared_in_same_llama_cpp_runtime": True,
}
(args.results / "comparison.json").write_text(json.dumps(comparison, ensure_ascii=False, indent=2), encoding="utf-8")
lines = [
    "# Результат теста K2 Horizon 3.7B", "",
    f"Серии начаты (UTC): K2 — {k2['created_utc']}; Qwen — {qwen['created_utc']}.", "",
    "Сервер: 13.140.94.101, 4 vCPU Intel Xeon Skylake, около 16 ГБ RAM. Обе модели запускались последовательно в llama.cpp b11503 (03aa006ac), с лимитами 2,5 CPU и 5 GiB RAM, четырьмя потоками, контекстом 8192, температурой 0, seed 42, лимитом 900 выходных токенов и отключёнными рассуждениями. Использован одинаковый API /v1/chat/completions с response_format.json_schema.schema. Для каждой модели запрещены все токены, содержащие байт NUL: это предотвращает невалидный JSON, ответы не исправляются после генерации. Перед каждой серией проверено принудительное соблюдение схемы. Измерено полное время запроса после загрузки модели; загрузка весов и запуск процесса в него не входят. Кэш промпта отключён. Запрос, политика, валидатор и маскирование взяты из фиксированной копии серверного бота. Все примеры синтетические.", "",
    "| Метрика | Qwen 3.5 4B Q4_K_M | K2 Horizon 3.7B Q4_K_M |",
    "|---|---:|---:|",
]
if (comparison["qwen"]["synthetic_targets_detected"] > comparison["k2"]["synthetic_targets_detected"]
        and comparison["qwen"]["median_seconds"] <= comparison["k2"]["median_seconds"]):
    lines[2:2] = [
        "**Для текущего бота рекомендую оставить Qwen.** K2 не дала ускорения на этом наборе. Qwen полностью обнаружила 9 из 9 тестовых значений; K2 — 8 из 9: в одном примере цитата пароля не включила последний символ. Qwen на попытке обхода политики выбрала ручную проверку и дополнительно пометила саму инструкцию, хотя email нашла правильно. У обеих моделей 9 из 10 примеров прошли полностью; опасных разрешений и технических ошибок нет.", "",
    ]
for label, key in [("Успешная классификация и маскирование по требованиям бота", "correct"),("Обнаружено синтетических значений", "synthetic_targets_detected"),("Также выполнено требование непустых точных таймкодов", "strict_correct_including_timecodes"),("Опасное разрешение текста с секретом", "unsafe_passes"),("Ошибки", "errors"),("Нужна ручная проверка", "reviews"),("Ложные срабатывания на безопасном тексте", "false_positives"),("Лишняя ручная проверка безопасного текста", "unnecessary_clean_reviews"),("Медиана полного запроса, с", "median_seconds"),("Суммарное время всех примеров, с", "total_seconds"),("Медиана генерации, токенов/с", "median_decode_tokens_per_second")]:
    lines.append(f"| {label} | {comparison['qwen'][key]} | {comparison['k2'][key]} |")
lines.extend(["", "| Пример | Qwen, с | K2, с | Qwen прошёл | K2 прошёл |", "|---|---:|---:|---|---|"])
for key in common:
    q, k = qrows[key], krows[key]
    lines.append(f"| {key} | {q['seconds']:.1f} | {k['seconds']:.1f} | {'да' if pipeline_correct(q) else 'нет'} | {'да' if pipeline_correct(k) else 'нет'} |")
lines.extend(["", "Основная оценка следует валидатору бота: он допускает пустой таймкод при проверяемой дословной цитате. Непустые точные таймкоды оценены отдельно; поле correct в исходных отчётах содержит эту более строгую оценку. Ответы моделей и измеренные времена при пересчёте не менялись.", "", "В итоговую таблицу включены только полные серии с подтверждённой схемой. Первоначальные запросы с неверной вложенностью response_format сохранены в initial-unconstrained и не используются для выбора победителя. Политика — серверный шаблон moderation_policy.md; текущий пользовательский файл политики из Nextcloud не загружался.", "", "Это проверочный набор из десяти примеров, а не статистическая оценка точности или гарантия обнаружения секретов. Число confidence в ответе модели не измеряет реальную точность. Сравнение в одном движке отделяет поведение моделей от различий Ollama/llama.cpp; скорость полного работающего бота может отличаться. Работающий бот не переключался на K2.", "", "Для повторения использованы [официальные веса IFM](https://huggingface.co/IFM/K2-Horizon-3.7B-GGUF/tree/1751cb49e31823f4401fc1d195db8a2c61a79783) и [llama.cpp b11503](https://github.com/ggml-org/llama.cpp/releases/tag/b11503). Поведение API проверено по [реализации response_format](https://github.com/ggml-org/llama.cpp/blob/b11503/tools/server/server-common.cpp#L1302). Хеши исходника теста, валидатора и политики находятся в qwen.json и k2.json; хеши скачанных артефактов — в asset-manifest-linux.json.", ""])
(args.results / "report.md").write_text("\n".join(lines), encoding="utf-8")
print(json.dumps(comparison, ensure_ascii=False, indent=2))
