"""Prepare isolated ASR test assets; never touch production code, state or model volumes."""
import datetime,hashlib,json,os,subprocess
from pathlib import Path
ROOT=Path("/root/gigaam-benchmark-20261010")
PREVIOUS=Path("/root/parakeet-benchmark-20261010")
ROOT.mkdir(exist_ok=True)
for name in ["results","models","private","synthetic","tts"]:
 (ROOT/name).mkdir(exist_ok=True)
os.chmod(ROOT/"private",0o700)
source=json.loads((PREVIOUS/"source.json").read_text())
assert source["material_id"]=="IZEh5vJIyvvd" and 493<source["duration"]<494
assert hashlib.sha256((PREVIOUS/"input.wav").read_bytes()).hexdigest()==source["audio_sha256"]
configuration=json.loads((PREVIOUS/"configuration.json").read_text())
image=configuration["bot_image"]
check=subprocess.run(["docker","image","inspect",image],capture_output=True)
if check.returncode!=0:
 image=subprocess.check_output(["docker","inspect","--format","{{.Image}}","nextcloud-tgbot"],text=True).strip()
baseline={}
for name in ["whisper","parakeet"]:
 baseline[name]=json.loads((PREVIOUS/"results"/(name+".json")).read_text())
(ROOT/"baseline.json").write_text(json.dumps(baseline,indent=2))
(ROOT/"source.json").write_text(json.dumps(source,indent=2))
manifest={
 "created_utc":datetime.datetime.now(datetime.timezone.utc).isoformat(),
 "image":image,"cpu_limit":1,"memory_gib":4,
 "previous_venv":str(PREVIOUS/"venv"),
 "previous_root":str(PREVIOUS),
 "audio_seconds":source["duration"],"audio_sha256":source["audio_sha256"],
 "model_name":"gigaam-v3-e2e-rnnt",
 "model_repository":"istupakov/gigaam-v3-onnx",
 "synthetic_voice_repository":"rhasspy/piper-voices",
 "network_disabled_during_inference":True,
}
(ROOT/"configuration.json").write_text(json.dumps(manifest,indent=2))
print(json.dumps(manifest))

