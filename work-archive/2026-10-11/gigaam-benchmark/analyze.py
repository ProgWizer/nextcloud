"""Summarize ASR measurements without exporting private meeting text."""
import datetime,json,statistics,subprocess,sys
from pathlib import Path
ROOT=Path("/root/gigaam-benchmark-20261010")
sys.path.insert(0,str(ROOT/"tts-deps"))
from metrics import normalize,distance
assert normalize("240 000₽") == normalize("двести сорок тысяч рублей")
assert normalize("24 000₽") != normalize("двести сорок тысяч рублей")
assert normalize("не удалять") != normalize("удалять")
def load(name):return json.loads((ROOT/name).read_text())
data={m:load("results/"+m+".json") for m in ["gigaam-int8","gigaam-fp32","parakeet"]}
whisper_synthetic=load("results/whisper-synthetic.json")
baselines=load("baseline.json")
report={"created_utc":datetime.datetime.now(datetime.timezone.utc).isoformat(),
 "source":load("source.json"),"configuration":load("configuration.json"),"model_manifest":load("model-manifest.json"),
 "meeting_ground_truth_available":False,
 "quality_limitations":["Эталоны заданы для синтетической речи Piper: это небольшой набор, не оценка точности на всех реальных встречах.",
                       "Для записи встречи ручного эталона нет. Расхождение с Whisper не является процентом ошибок распознавания.",
                       "Время Whisper на полной записи взято из предыдущего прогона на том же сервере с лимитом 1 CPU / 4 ГиБ и одним потоком.",
                       "На сервере с 4 vCPU работали другие задачи; каждому тестовому контейнеру выделен лимит 1 CPU."],
 "models":{}}
def synthetic_summary(cases):
 for case in cases:
  q=distance(case["reference"],case["hypothesis"])
  q["wer"]=q.pop("rate")
  case["quality"]=q
  normal=" ".join(normalize(case["hypothesis"]))
  for entity in case["entities"]:
   entity["found"]=" ".join(normalize(entity["entity"])) in normal
 def aggregate(selected):
  selected=[c for c in selected if c["quality"]["reference_words"]]
  total=sum(c["quality"]["reference_words"] for c in selected)
  edits=sum(c["quality"]["edit_count"] for c in selected)
  entities=[e for c in selected for e in c["entities"]]
  return {"reference_words":total,"edit_count":edits,"wer":edits/total if total else None,
          "entities_found":sum(e["found"] for e in entities),"entities_total":len(entities),
          "seconds":sum(c["seconds"] for c in selected),"audio_seconds":sum(c["audio_seconds"] for c in selected)}
 return {"clean":aggregate([c for c in cases if c["id"]!="silence" and not c["id"].endswith("_noise")]),
         "noisy":aggregate([c for c in cases if c["id"].endswith("_noise")]),
         "all_speech":aggregate(cases),"silence_ok":next(c["silence_ok"] for c in cases if c["id"]=="silence"),
         "cases":cases}
for model,value in data.items():
 assert value["complete"]
 runs=value["runs"]
 report["models"][model]={"mean_seconds":statistics.mean(r["seconds"] for r in runs),
   "mean_cpu_seconds":statistics.mean(r["cpu_seconds"] for r in runs),
   "run_seconds":[r["seconds"] for r in runs],"speed_times_realtime":statistics.mean(r["speed_times_realtime"] for r in runs),
   "peak_rss_mib":max(r["peak_rss_mib"] for r in runs),"process_peak_rss_mib":value["peak_rss_mib"],
   "load_seconds":value["load_seconds"],"warm_seconds":value["warm_seconds"],"repeat_identical":value["repeat_identical"] if len(runs)>1 else None,
   "timestamp_errors":[e for r in runs for e in r["timestamp_errors"]],
   "segments":runs[0]["segments"],"characters":runs[0]["characters"],
   "first_speech_start":runs[0]["first_speech_start"],"last_speech_end":runs[0]["last_speech_end"],
   "disagreement_vs_whisper":distance(json.loads((Path(report["configuration"]["previous_root"])/"private/whisper-run-1.json").read_text())["text"],json.loads((ROOT/"private"/(model+"-run-1.json")).read_text())["text"]),
   "synthetic":synthetic_summary(value["synthetic"])}
w=baselines["whisper"]
report["models"]["whisper"]={"mean_seconds":statistics.mean(r["seconds"] for r in w["runs"]),
 "run_seconds":[r["seconds"] for r in w["runs"]],"peak_rss_mib":max(r["peak_rss_mib"] for r in w["runs"]),
 "load_seconds":w["load_seconds"],"baseline_previous_run":True,"synthetic":synthetic_summary(whisper_synthetic["synthetic"])}
for model in ["gigaam-int8","gigaam-fp32"]:
 row=report["models"][model]
 row["speedup_vs_whisper_1cpu"]=report["models"]["whisper"]["mean_seconds"]/row["mean_seconds"]
 row["speedup_vs_parakeet_1cpu"]=report["models"]["parakeet"]["mean_seconds"]/row["mean_seconds"]
 row["speedup_vs_original_whisper_log_3_5cpu"]=194/row["mean_seconds"]
int8=json.loads((ROOT/"private/gigaam-int8-run-1.json").read_text())["summary"]["text_sha256"]
fp32=json.loads((ROOT/"private/gigaam-fp32-run-1.json").read_text())["summary"]["text_sha256"]
report["int8_and_fp32_meeting_text_identical"]=int8==fp32
report["normalization"]="Нижний регистр; ё -> е; пунктуация удалена; числа, группы тысяч и знак рубля приведены к словам. Имена и отрицания сохраняются."
state=json.loads(subprocess.check_output(["docker","inspect","--format","{{json .State}}","nextcloud-tgbot"],text=True))
report["production_bot_after"]={"running":state["Running"],"health":state.get("Health",{}).get("Status"),
                              "started_at":state["StartedAt"]}
(ROOT/"results/summary.json").write_text(json.dumps(report,ensure_ascii=False,indent=2))
for model,value in data.items():
 value["normalization"]=report["normalization"]
 (ROOT/"results"/(model+".json")).write_text(json.dumps(value,ensure_ascii=False,indent=2))
whisper_synthetic["normalization"]=report["normalization"]
(ROOT/"results/whisper-synthetic.json").write_text(json.dumps(whisper_synthetic,ensure_ascii=False,indent=2))
lines=["Тест GigaAM v3 E2E RNNT на сервере 13.140.94.101",
 "Дата (Москва): "+datetime.datetime.fromisoformat(report["created_utc"]).astimezone(datetime.timezone(datetime.timedelta(hours=3))).strftime("%d.%m.%Y %H:%M:%S"),
 "Запись: "+str(report["source"]["duration"])+" с",
 "Условия: CPU quota 1, 1 поток ONNX, RAM limit 4 GiB, Silero VAD до 25 с, batch=1.",
 "ASR выполнялся offline. Рабочий бот, его состояние и конфигурация не менялись.",
 "",
 "Модель | Время, с | Загрузка, с | Peak RSS, MiB | WER синтетика чистая | WER синтетика шум",
]
for name in ["gigaam-int8","gigaam-fp32","parakeet","whisper"]:
 r=report["models"][name];s=r["synthetic"]
 lines.append(f"{name} | {r['mean_seconds']:.3f} | {r['load_seconds']:.3f} | {r['peak_rss_mib']:.1f} | {s['clean']['wer']:.4f} | {s['noisy']['wer']:.4f}")
lines+=["","Таймкоды и стабильность:"]
for name in ["gigaam-int8","gigaam-fp32","parakeet"]:
 r=report["models"][name]
 repeat="да" if r["repeat_identical"] else "нет" if r["repeat_identical"] is False else "не проверялось (один прогон)"
 lines.append(f"{name}: прогоны {r['run_seconds']}; сегменты {r['segments']}; ошибки таймкодов {r['timestamp_errors']}; одинаковые повторы: {repeat}.")
lines+=["","Проверки известных фрагментов и тишины:"]
for name,r in report["models"].items():
 s=r["synthetic"]
 lines.append(f"{name}: чистая речь {s['clean']['entities_found']}/{s['clean']['entities_total']}; шум {s['noisy']['entities_found']}/{s['noisy']['entities_total']}; тишина без выдуманного текста: {'да' if s['silence_ok'] else 'нет'}.")
lines+=["","Ограничения:"]+report["quality_limitations"]
lines += ["Нормализация WER: " + report["normalization"]]
lines+=["","Распознавание синтетических примеров:"]
for case in whisper_synthetic["synthetic"]:
 lines+=["","Пример: "+case["id"],"Эталон: "+case["reference"]]
 for name,r in report["models"].items():
  item=next(c for c in r["synthetic"]["cases"] if c["id"]==case["id"])
  lines.append(name+": "+item["hypothesis"])
(ROOT/"results/report.txt").write_text("\n".join(lines)+"\n",encoding="utf-8")
compact={k:v for k,v in report.items() if k in ["created_utc","production_bot_after","int8_and_fp32_meeting_text_identical"]}
compact["models"]={}
for name,r in report["models"].items():
 compact["models"][name]={k:v for k,v in r.items() if k!="synthetic"}
 compact["models"][name]["synthetic"]={k:v for k,v in r["synthetic"].items() if k!="cases"}
print(json.dumps(compact,ensure_ascii=False,indent=2))

