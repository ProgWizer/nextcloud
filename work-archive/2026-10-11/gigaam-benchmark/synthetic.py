"""Create reproducible Russian speech fixtures using an offline Piper voice."""
import hashlib,importlib.metadata,json,os,subprocess,sys,wave
from pathlib import Path
import numpy as np
ROOT=Path("/bench")
sys.path.insert(0,str(ROOT/"tts-deps"))
from piper import PiperVoice
voice=ROOT/"tts/ru/ru_RU/denis/medium/ru_RU-denis-medium.onnx"
voice=PiperVoice.load(str(voice))
cases=[
 {"id":"meeting","text":"Сегодня обсудили план обновления сервера. Сначала проверим резервную копию, затем установим новую версию. После проверки Олег сообщит команде о результате.","entities":["резервную копию","новую версию","олег"]},
 {"id":"numbers","text":"Дата встречи: пятнадцать октября. Начало: девять тридцать. Бюджет: двести сорок тысяч рублей. Нужно подготовить три документа и отправить их Анне.","entities":["пятнадцать октября","девять тридцать","двести сорок тысяч","три документа","анне"]},
 {"id":"negation","text":"Старую базу данных не удалять. Не отправляйте документы клиенту, пока руководитель не подтвердит результат проверки. Перезапуск сервера пока отменён.","entities":["не удалять","не отправляйте","не подтвердит","отменен"]},
 {"id":"technical","text":"Настройте контейнер распознавания речи. Проверьте загрузку процессора, объём оперативной памяти и журнал ошибок. Исходную запись сохраняем отдельно от расшифровки.","entities":["контейнер","процессора","оперативной памяти","отдельно"]},
 {"id":"names","text":"Алексей Морозов подготовит отчёт. Екатерина Соколова проверит договор. Михаил Орлов отвечает за московский филиал. Ответственных менять не нужно.","entities":["алексей морозов","екатерина соколова","михаил орлов","не нужно"]},
]
for case in cases:
 p=ROOT/"synthetic"/(case["id"]+".raw.wav")
 with wave.open(str(p),"wb") as output:voice.synthesize_wav(case["text"],output)
 target=ROOT/"synthetic"/(case["id"]+".wav")
 subprocess.run(["ffmpeg","-hide_banner","-loglevel","error","-y","-i",str(p),"-ar","16000","-ac","1","-c:a","pcm_s16le",str(target)],check=True)
 case["file"]=target.name
 with wave.open(str(target)) as audio:
  case["duration"]=audio.getnframes()/audio.getframerate()
 case["sha256"]=hashlib.sha256(target.read_bytes()).hexdigest()
for clean_id in ["meeting","numbers"]:
 clean=next(c for c in cases if c["id"]==clean_id)
 with wave.open(str(ROOT/"synthetic"/clean["file"])) as audio:
  samples=np.frombuffer(audio.readframes(audio.getnframes()),dtype=np.int16).astype(np.float32)/32768
 rng=np.random.default_rng(42)
 noise=rng.standard_normal(len(samples)).astype(np.float32)
 signal_rms=float(np.sqrt(np.mean(samples**2)))
 noise*=signal_rms/(10**(12/20))/np.sqrt(np.mean(noise**2))
 mixed=np.clip(samples+noise,-1,1)
 name=clean_id+"_noise"
 target=ROOT/"synthetic"/(name+".wav")
 with wave.open(str(target),"wb") as output:
  output.setnchannels(1);output.setsampwidth(2);output.setframerate(16000)
  output.writeframes((mixed*32767).astype(np.int16).tobytes())
 cases.append({**clean,"id":name,"file":target.name,"noise_snr_db":12,"sha256":hashlib.sha256(target.read_bytes()).hexdigest()})
silence=ROOT/"synthetic/silence.wav"
with wave.open(str(silence),"wb") as output:
 output.setnchannels(1);output.setsampwidth(2);output.setframerate(16000);output.writeframes(b"\0\0"*16000*5)
cases.append({"id":"silence","file":silence.name,"text":"","entities":[],"duration":5,"sha256":hashlib.sha256(silence.read_bytes()).hexdigest()})
manifest={"tts":"Piper, ru_RU-denis-medium","piper_version":importlib.metadata.version("piper-tts"),
 "synthetic_only":True,"seed":42,"noise_snr_db":12,"cases":cases}
(ROOT/"synthetic/cases.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
print(json.dumps({"synthetic_cases":len(cases),"audio_seconds":sum(c["duration"] for c in cases)},ensure_ascii=False),flush=True)

