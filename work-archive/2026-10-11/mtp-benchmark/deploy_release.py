"""Guarded, narrow deployment with a verified code snapshot and retained image."""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import time

EXPERIMENT = Path(__file__).resolve().parent
PROJECT = Path('/root/nextcloud')
RELEASE = EXPERIMENT / 'release'
STATE = EXPERIMENT / 'deployment.json'
PREFIX = ['docker', 'compose', '-f', str(PROJECT / 'tgbot/compose.yml'), '-f', str(PROJECT / 'tgbot/compose.fast.yml')]
ASR_SETTING_NAMES = ['ASR_MODEL', 'ASR_MODEL_DIR', 'ASR_CPU_THREADS', 'ASR_MAX_SPEECH_SECONDS', 'ASR_VAD_MIN_SILENCE_MS', 'WHISPER_MODEL', 'WHISPER_BATCH_SIZE']


def run(args, check=True, capture=True):
    result = subprocess.run(args, text=True, capture_output=capture)
    if check and result.returncode:
        # Don't include arbitrary server logs or expanded configuration in errors.
        raise RuntimeError('Command failed: ' + ' '.join(args[:3]) + '; exit=' + str(result.returncode))
    return result.stdout.strip() if capture else None


def digest(path):
    if not path.is_file():
        return None
    hasher = hashlib.sha256()
    with path.open('rb') as source:
        for block in iter(lambda: source.read(8 * 1024 * 1024), b''):
            hasher.update(block)
    return hasher.hexdigest()


def bot_settings(names):
    # Only named non-secret runtime settings, never the container's full Env.
    code = 'import json,os; print(json.dumps({k:os.getenv(k) for k in ' + repr(names) + '}))'
    return json.loads(run(['docker', 'exec', 'nextcloud-tgbot', 'python', '-c', code]))


def checked_path(name):
    path = (PROJECT / name).resolve()
    assert path.is_relative_to(PROJECT.resolve())
    return path


def check_files(manifest, key):
    for name, record in manifest.items():
        assert digest(checked_path(name)) == record[key], 'Concurrent edit detected: ' + name


def idle():
    # Only numeric resource use and temporary-directory presence; no user content.
    models = run(['docker', 'exec', 'nextcloud-moderator', 'ollama', 'ps'])
    if len(models.splitlines()) > 1:
        return False
    count = run(['docker', 'exec', 'nextcloud-tgbot', 'python', '-c',
                 'from pathlib import Path; print(sum(p.is_dir() and p.name.startswith(("meeting-","gpt-draft-")) for p in Path("/tmp").iterdir()))'])
    return count == '0'


def await_idle():
    stable = 0
    deadline = time.monotonic() + 900
    while stable < 6:
        if time.monotonic() > deadline:
            raise TimeoutError('Bot still active; deployment not started')
        stable = stable + 1 if idle() else 0
        time.sleep(5)


def health(name, timeout=240):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = run(['docker', 'inspect', name, '--format', '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}'])
        if status == 'running healthy':
            return
        if status.startswith(('exited', 'dead')) or 'unhealthy' in status:
            raise RuntimeError(name + ' failed healthcheck')
        time.sleep(5)
    raise TimeoutError(name + ' healthcheck timed out')


def prepare():
    assert not STATE.exists(), 'Deployment already prepared; use saved state'
    selection = json.loads((EXPERIMENT / 'selection.json').read_text())
    assert selection['state'] == 'validated', 'Model validation must finish before preparing deployment'
    manifest = json.loads((RELEASE / 'manifest.json').read_text())
    check_files(manifest, 'before_sha256')
    for name, record in manifest.items():
        assert digest(RELEASE / name) == record['after_sha256']
    run(PREFIX + ['config', '--quiet'])
    old_image = run(['docker', 'inspect', 'nextcloud-tgbot', '--format', '{{.Image}}'])
    runtime = json.loads((EXPERIMENT / 'runtime.json').read_text())
    assert old_image == runtime['bot_image'], 'Production image changed during tests'
    assert run(['docker', 'inspect', 'nextcloud-moderator', '--format', '{{.Image}}']) == runtime['ollama_image']
    image_tag = run(['docker', 'inspect', 'nextcloud-tgbot', '--format', '{{.Config.Image}}'])
    assert image_tag in run(PREFIX + ['config', '--images']).splitlines(), 'Compose image does not match deployed tag'
    asr_settings = bot_settings(ASR_SETTING_NAMES)
    stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
    old_tag = 'nextcloud-tgbot:before-prompt-' + stamp.lower()
    new_tag = 'nextcloud-tgbot:prompt-' + stamp.lower()
    snapshot = PROJECT / 'backups' / ('moderation-' + stamp)
    snapshot.mkdir(mode=0o700, parents=True)
    for name, record in manifest.items():
        if record['before_sha256'] is not None:
            target = snapshot / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(checked_path(name), target)
            assert digest(target) == record['before_sha256']
    run(['docker', 'image', 'tag', old_image, old_tag])
    assert run(['docker', 'image', 'inspect', old_tag, '--format', '{{.Id}}']) == old_image
    # Build from the exact deployed image; unrelated dirty source files are not
    # silently included. Normal Dockerfile is patched for subsequent standard builds.
    overlay = RELEASE / 'tgbot/Dockerfile.deploy'
    overlay.write_text('FROM ' + old_tag + '\nCOPY moderation.py test_prompt_policy.py moderation_policy.md /app/\n')
    shutil.copy2(EXPERIMENT / 'candidate/moderation_policy.md', RELEASE / 'tgbot/moderation_policy.md')
    run(['docker', 'build', '--pull=false', '-t', new_tag, '-f', str(overlay), str(RELEASE / 'tgbot')], capture=False)
    unit = subprocess.run(['docker', 'run', '--rm', '--network', 'none', '--cpus', '0.5', '--memory', '1g', '--entrypoint', 'python',
                           new_tag, '-m', 'unittest', 'discover', '-p', 'test_*.py', '-v'], capture_output=True, text=True)
    unit_log = unit.stdout + unit.stderr
    (EXPERIMENT / 'results/unit-tests.log').write_text(unit_log)
    if unit.returncode:
        raise RuntimeError('Synthetic unit tests failed; see results/unit-tests.log')
    count = re.search(r'Ran (\d+) tests? in', unit_log)
    assert count, 'Unit test count was not confirmed'
    unit_tests = {'passed': True, 'count': int(count.group(1))}
    print('UNIT_TESTS_PASSED ' + str(unit_tests['count']), flush=True)
    new_image = run(['docker', 'image', 'inspect', new_tag, '--format', '{{.Id}}'])
    state = {'state': 'prepared', 'selected': selection['selected'], 'old_image': old_image, 'new_image': new_image,
             'image_tag': image_tag, 'old_tag': old_tag, 'new_tag': new_tag, 'snapshot': str(snapshot), 'manifest': manifest,
             'asr_settings': asr_settings, 'unit_tests': unit_tests,
             'fast_compose_sha256': digest(PROJECT / 'tgbot/compose.fast.yml')}
    STATE.write_text(json.dumps(state, indent=2))
    (snapshot / 'snapshot.json').write_text(json.dumps(state, indent=2))
    print('PREPARED: verified snapshot and tested overlay image', flush=True)


def install_selected_model(selected):
    if selected == 'q4-prompt':
        return
    tags = {'q4-mtp': '4b-mtp-q4_K_M', 'q8-prompt': '4b-q8_0', 'q8-mtp': '4b-mtp-q8_0'}
    tag = tags[selected]
    source = EXPERIMENT / 'ollama/models'
    target = Path('/var/lib/docker/volumes/nextcloud_moderation_models/_data/models')
    model_path = Path('manifests/registry.ollama.ai/library/qwen3.5') / tag
    manifest = json.loads((source / model_path).read_text())
    for layer in [manifest['config'], *manifest['layers']]:
        blob = Path('blobs') / layer['digest'].replace(':', '-')
        expected = layer['digest'].split(':', 1)[1]
        incoming = source / blob
        assert incoming.stat().st_size == layer['size'] and digest(incoming) == expected
        destination = target / blob
        if destination.exists():
            assert destination.stat().st_size == layer['size'] and digest(destination) == expected
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.link(incoming, destination)
    destination = target / model_path
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        assert destination.read_bytes() == (source / model_path).read_bytes()
    else:
        shutil.copy2(source / model_path, destination)
    print('MODEL_READY: verified weights installed, existing tags untouched', flush=True)


def apply():
    state = json.loads(STATE.read_text())
    assert state['state'] == 'prepared'
    assert run(['docker', 'inspect', 'nextcloud-tgbot', '--format', '{{.Image}}']) == state['old_image']
    # Large weight hashes finish before the final idle window, so a recording
    # cannot begin during a long verification gap before the restart.
    install_selected_model(state['selected'])
    await_idle()
    assert run(['docker', 'inspect', 'nextcloud-tgbot', '--format', '{{.Image}}']) == state['old_image']
    check_files(state['manifest'], 'before_sha256')
    assert bot_settings(ASR_SETTING_NAMES) == state['asr_settings'], 'ASR configuration changed since preparation'
    assert digest(PROJECT / 'tgbot/compose.fast.yml') == state['fast_compose_sha256']
    for name in state['manifest']:
        shutil.copy2(RELEASE / name, checked_path(name))
    state['state'] = 'files_applied'
    STATE.write_text(json.dumps(state, indent=2))
    run(PREFIX + ['config', '--quiet'])
    assert state['image_tag'] in run(PREFIX + ['config', '--images']).splitlines()
    run(['docker', 'image', 'tag', state['new_tag'], state['image_tag']])
    # This updates only the bot and, if its tested memory budget changed, moderator.
    before_compose = (Path(state['snapshot']) / 'tgbot/compose.yml').read_text()
    after_compose = (PROJECT / 'tgbot/compose.yml').read_text()
    if '    mem_limit: 7g\n' in after_compose and '    mem_limit: 7g\n' not in before_compose:
        run(PREFIX + ['up', '-d', '--no-build', '--pull', 'never', '--no-deps', 'moderator'], capture=False)
        health('nextcloud-moderator', 120)
    run(PREFIX + ['up', '-d', '--no-build', '--pull', 'never', '--no-deps', 'tgbot'], capture=False)
    health('nextcloud-tgbot')
    assert run(['docker', 'inspect', 'nextcloud-tgbot', '--format', '{{.Image}}']) == state['new_image']
    loaded_hash = run(['docker', 'exec', 'nextcloud-tgbot', 'python', '-c',
                       'import hashlib,pathlib; print(hashlib.sha256(pathlib.Path("/app/moderation.py").read_bytes()).hexdigest())'])
    assert loaded_hash == state['manifest']['tgbot/moderation.py']['after_sha256']
    settings = bot_settings(['OLLAMA_MODEL', 'OLLAMA_DRAFT_NUM_PREDICT'] + ASR_SETTING_NAMES)
    tags = {'q4-prompt': '4b-q4_K_M', 'q4-mtp': '4b-mtp-q4_K_M', 'q8-prompt': '4b-q8_0', 'q8-mtp': '4b-mtp-q8_0'}
    assert settings['OLLAMA_MODEL'] == 'qwen3.5:' + tags[state['selected']]
    assert int(settings['OLLAMA_DRAFT_NUM_PREDICT']) == (2 if state['selected'].endswith('mtp') else 0)
    assert {k: settings[k] for k in ASR_SETTING_NAMES} == state['asr_settings'], 'ASR configuration was not preserved'
    output = run(['docker', 'exec', '-u', 'www-data', 'nextcloud-app', 'php', 'occ', 'status', '--output=json'])
    nextcloud = json.loads(output)
    assert nextcloud.get('installed') and not nextcloud.get('maintenance') and not nextcloud.get('needsDbUpgrade')
    state.update(state='deployed', runtime_settings=settings, nextcloud_version=nextcloud.get('versionstring'), deployed_utc=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
    STATE.write_text(json.dumps(state, indent=2))
    print('DEPLOYED: bot healthy; Nextcloud healthy', flush=True)


def rollback():
    state = json.loads(STATE.read_text())
    assert state['state'] in {'files_applied', 'deployed'}
    # Never erase an owner edit made after our deployment.
    check_files(state['manifest'], 'after_sha256')
    for name, record in state['manifest'].items():
        target = checked_path(name)
        if record['before_sha256'] is None:
            target.unlink()
        else:
            original = Path(state['snapshot']) / name
            assert digest(original) == record['before_sha256']
            shutil.copy2(original, target)
    run(PREFIX + ['config', '--quiet'])
    run(['docker', 'image', 'tag', state['old_tag'], state['image_tag']])
    run(PREFIX + ['up', '-d', '--no-build', '--pull', 'never', '--no-deps', 'moderator', 'tgbot'], capture=False)
    health('nextcloud-moderator', 120)
    health('nextcloud-tgbot')
    state['state'] = 'rolled_back'
    STATE.write_text(json.dumps(state, indent=2))
    print('ROLLED_BACK: original code/config/image restored', flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['prepare', 'apply', 'rollback'])
    args = parser.parse_args()
    {'prepare': prepare, 'apply': apply, 'rollback': rollback}[args.action]()
