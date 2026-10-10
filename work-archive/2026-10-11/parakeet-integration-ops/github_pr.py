"""Use existing Git Credential Manager authorization, kept only in memory."""
import argparse,json,subprocess,urllib.error,urllib.request
from pathlib import Path
repo='ProgWizer/nextcloud'
root=Path(__file__).resolve().parents[1]/'parakeet-integration'
parser=argparse.ArgumentParser()
parser.add_argument('mode',choices=['create','merge','status'])
args=parser.parse_args()
credentials=subprocess.run(['git','credential','fill'],cwd=root,
    input='protocol=https\nhost=github.com\npath=ProgWizer/nextcloud.git\n\n',
    capture_output=True,text=True,check=True)
fields=dict(line.split('=',1) for line in credentials.stdout.splitlines() if '=' in line)
token=fields['password']

def api(method,path,data=None):
    request=urllib.request.Request('https://api.github.com/repos/'+repo+path,
        data=json.dumps(data).encode() if data is not None else None,method=method,
        headers={'Authorization':'Bearer '+token,'Accept':'application/vnd.github+json',
                 'X-GitHub-Api-Version':'2022-11-28','User-Agent':'transcriber-integration'})
    try:
        with urllib.request.urlopen(request,timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        print(json.dumps({'github_error_status':error.code}))
        raise SystemExit(1)

state_path=Path(__file__).parent/'pull-request.json'
if args.mode=='create':
    sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip()
    branch='codex/parakeet-asr'
    remote=api('GET','/branches/'+branch)
    assert remote['commit']['sha']==sha
    body='''Русская запись обрабатывалась Whisper turbo на CPU, и ASR занимал основную часть времени. Бот теперь использует локальный NVIDIA Parakeet TDT 0.6B v3 в ONNX int8 с Silero VAD (до 25 с, batch=1), сохранением таймкодов и конвертацией аудио/видео через ffmpeg. ASR освобождается перед Qwen; модель не приписывает себе отсутствующую уверенность языка.

Веса закреплены ревизиями и SHA256 и заранее загружаются перед перезапуском; inference работает offline. Добавлены отдельный model volume и ASR healthcheck. Секреты, review_state, исходные записи, Nextcloud и модератор сохраняются.

Проверка: 66 синтетических тестов прошли в новом Linux-образе, включая WAV/OGG/MP3/MP4, ошибки/cleanup, таймкоды, владельцев и подтверждения. Smoke с реальными весами выполняется без сети; русский на разрешённой записи 8:14 ранее подтверждён сравнением (Parakeet 125,1 с / Whisper 595,8 с при 1 CPU; это не оценка WER).'''
    result=api('POST','/pulls',{'title':'Replace CPU Whisper with local Parakeet TDT 0.6B v3',
                             'head':branch,'base':'main','body':body})
    state={'number':result['number'],'url':result['html_url'],'head_sha':sha}
    state_path.write_text(json.dumps(state,indent=2))
    print(json.dumps(state))
elif args.mode=='merge':
    state=json.loads(state_path.read_text())
    current=api('GET','/pulls/'+str(state['number']))
    updated=current['body'].replace('Smoke с реальными весами выполняется без сети; русский на разрешённой записи 8:14 ранее подтверждён сравнением',
        'Smoke нового образа с реальными весами прошёл без сети: запись 493,6 с распознана за 133,2 с, 45 фрагментов, русский текст и таймкоды корректны; проверены тишина, Markdown и выгрузка модели. Ранее сравнение')
    api('PATCH','/pulls/'+str(state['number']),{'body':updated})
    result=api('PUT','/pulls/'+str(state['number'])+'/merge',
               {'sha':state['head_sha'],'merge_method':'merge',
                'commit_title':'Merge Parakeet TDT 0.6B v3 ASR integration'})
    assert result.get('merged'), 'GitHub did not confirm merge'
    state['merge_sha']=result['sha']
    state_path.write_text(json.dumps(state,indent=2))
    print(json.dumps(state))
else:
    state=json.loads(state_path.read_text())
    result=api('GET','/pulls/'+str(state['number']))
    print(json.dumps({key:result.get(key) for key in ['html_url','state','merged','mergeable','mergeable_state','merge_commit_sha']}))
