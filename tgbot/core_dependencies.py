"""Check core dependencies, including imports inside request handlers."""
import ast
from importlib.util import find_spec
from pathlib import Path

OPTIONAL = {('bot_lock','msvcrt'),('speaker_diarization','pyannote'),
            ('speaker_diarization','sherpa_onnx'),('acoustic_voice_groups','sherpa_onnx'),
            ('telemost_browser','playwright'),('talk_browser','playwright'),
            ('meeting_capture','talk_capture_jobs')}
REQUIRED = {'bot','meeting_capture','web_workflow','web_access','web_commands',
            'miniapp_uploads','telemost_jobs','calendar_roster','media_runner',
            'service_role_health','core_dependencies'}

def verify(root=None):
    root = root or Path(__file__).parent
    files = {p.stem:p for p in root.glob('*.py') if not p.name.startswith('test')}
    errors = sorted(REQUIRED-files.keys())
    checked = set()
    for module,path in files.items():
        tree = ast.parse(path.read_bytes(),str(path))
        for node in ast.walk(tree):
            if isinstance(node,ast.Import):
                deps = [a.name for a in node.names]
            elif isinstance(node,ast.ImportFrom) and node.module:
                deps = [node.module]
            else:
                continue
            for dep in deps:
                key = dep.split('.')[0]
                if key in checked or key in files or (module,key) in OPTIONAL:
                    continue
                if find_spec(key) is None:
                    errors.append(f'{module}:{node.lineno} missing {key}')
                checked.add(key)
    if errors:
        raise RuntimeError('Core dependency check failed: '+', '.join(errors))
    return len(files)

if __name__=='__main__':
    print('Core modules checked:',verify())
