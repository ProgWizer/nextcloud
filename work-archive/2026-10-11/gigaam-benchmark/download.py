"""Fetch pinned public model assets and TTS dependencies in a setup-only container."""
import datetime,hashlib,importlib.metadata,json,os,subprocess,sys,time
from pathlib import Path
ROOT=Path("/bench")
os.environ["HF_HUB_DISABLE_XET"]="1"
from huggingface_hub import HfApi,hf_hub_download
api=HfApi()
repo="istupakov/gigaam-v3-onnx"
revision=api.model_info(repo).sha
voice_repo="rhasspy/piper-voices"
voice_revision=api.model_info(voice_repo).sha
files=["config.json","v3_e2e_rnnt.yaml","v3_e2e_rnnt_vocab.txt"]
for part in ["encoder","decoder","joint"]:
 for suffix in [".onnx",".int8.onnx"]:
  files.append("v3_e2e_rnnt_"+part+suffix)
started=time.monotonic()
for name in files:
 print("DOWNLOADING "+name,flush=True)
 hf_hub_download(repo_id=repo,filename=name,revision=revision,local_dir=ROOT/"models/gigaam")
voice_prefix="ru/ru_RU/denis/medium/"
for name in ["ru_RU-denis-medium.onnx","ru_RU-denis-medium.onnx.json","MODEL_CARD"]:
 print("DOWNLOADING "+name,flush=True)
 target=hf_hub_download(repo_id=voice_repo,filename=voice_prefix+name,revision=voice_revision,local_dir=ROOT/"tts")
files_manifest={}
for p in (ROOT/"models/gigaam").iterdir():
 if p.is_file():
  files_manifest[p.name]={"bytes":p.stat().st_size,"sha256":hashlib.sha256(p.read_bytes()).hexdigest()}
manifest={"repository":repo,"revision":revision,"voice_repository":voice_repo,"voice_revision":voice_revision,
 "seconds":time.monotonic()-started,"versions":{n:importlib.metadata.version(n) for n in ["onnx-asr","onnxruntime","numpy"]},"files":files_manifest}
(ROOT/"model-manifest.json").write_text(json.dumps(manifest,indent=2))
print("DOWNLOADS_COMPLETE",flush=True)
# Dependencies are installed only into the isolated benchmark folder.
subprocess.run([sys.executable,"-m","pip","install","--disable-pip-version-check","--target","/bench/tts-deps","piper-tts==1.4.2","num2words==0.5.14"],check=True)
print("SETUP_COMPLETE",flush=True)

