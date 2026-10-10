"""Download public model weights and pin versions; no audio is recognized here."""
import hashlib,json,time,importlib.metadata
from pathlib import Path
from huggingface_hub import HfApi
import onnx_asr,onnxruntime
ROOT=Path('/bench')
options=onnxruntime.SessionOptions()
options.intra_op_num_threads=1
options.inter_op_num_threads=1
options.add_session_config_entry('session.intra_op.allow_spinning','0')
api=HfApi()
repo='istupakov/parakeet-tdt-0.6b-v3-onnx'
revision=api.model_info(repo).sha
print(json.dumps({'stage':'model_download','repository':repo,'revision':revision}),flush=True)
started=time.monotonic()
model=onnx_asr.load_model('nemo-parakeet-tdt-0.6b-v3',ROOT/'models/parakeet',quantization='int8',sess_options=options,providers=['CPUExecutionProvider'])
del model
vad=onnx_asr.load_vad('silero',ROOT/'models/vad',sess_options=options,providers=['CPUExecutionProvider'])
del vad
files={}
for name in ['parakeet','vad']:
    for file in sorted((ROOT/'models'/name).rglob('*')):
        if file.is_file() and '.cache' not in file.parts:
            files[str(file.relative_to(ROOT/'models'))]={'bytes':file.stat().st_size,'sha256':hashlib.file_digest(file.open('rb'),'sha256').hexdigest()}
manifest={'repository':repo,'revision_before_download':revision,'versions':{p:importlib.metadata.version(p) for p in ['onnx-asr','onnxruntime','faster-whisper','ctranslate2','numpy','huggingface-hub']},'files':files,'preparation_seconds':time.monotonic()-started}
(ROOT/'model-manifest.json').write_text(json.dumps(manifest,indent=2))
print(json.dumps({'stage':'models_ready','files':len(files),'seconds':manifest['preparation_seconds'],'versions':manifest['versions']}),flush=True)

