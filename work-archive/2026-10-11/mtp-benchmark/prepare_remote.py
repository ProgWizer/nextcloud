"""Fetch pinned public Ollama weights into an isolated test cache; no meeting data."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import time

ROOT = Path(__file__).resolve().parent
CACHE = ROOT / 'ollama' / 'models'
EXISTING = Path('/var/lib/docker/volumes/nextcloud_moderation_models/_data/models')
TAGS = ['4b-q4_K_M', '4b-mtp-q4_K_M', '4b-q8_0', '4b-mtp-q8_0']
REGISTRY = 'https://registry.ollama.ai/v2/library/qwen3.5'

def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(8 * 1024 * 1024), b''):
            h.update(block)
    return 'sha256:' + h.hexdigest()

def main():
    CACHE.mkdir(parents=True, exist_ok=True)
    (CACHE / 'blobs').mkdir(exist_ok=True)
    manifests = {}
    assets = {}
    for tag in TAGS:
        raw = subprocess.check_output(['curl', '-4', '-fLsS', '--retry', '3', '--connect-timeout', '20', REGISTRY + '/manifests/' + tag])
        manifest = json.loads(raw)
        manifests[tag] = manifest
        target = CACHE / 'manifests/registry.ollama.ai/library/qwen3.5' / tag
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        for layer in [manifest['config'], *manifest['layers']]:
            sha = layer['digest']
            destination = CACHE / 'blobs' / sha.replace(':', '-')
            if sha in assets:
                continue
            existing = EXISTING / 'blobs' / destination.name
            if destination.is_file() and destination.stat().st_size == layer['size'] and digest(destination) == sha:
                source = 'verified-test-cache'
            elif existing.is_file() and existing.stat().st_size == layer['size'] and digest(existing) == sha:
                # Hardlinks retain the bytes without changing the production cache.
                if destination.exists():
                    destination.unlink()
                destination.hardlink_to(existing)
                source = 'verified-existing-blob'
            else:
                partial = destination.with_suffix('.part')
                print('DOWNLOAD ' + tag + ' ' + layer['mediaType'] + ' ' + str(layer['size']), flush=True)
                subprocess.run(['curl', '-4', '-fL', '--retry', '4', '--connect-timeout', '20', '-C', '-', '-o', str(partial), REGISTRY + '/blobs/' + sha], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if partial.stat().st_size != layer['size'] or digest(partial) != sha:
                    raise RuntimeError('Downloaded blob failed size/SHA-256 verification')
                partial.replace(destination)
                source = 'official-registry'
            assets[sha] = {'size': layer['size'], 'media_type': layer['mediaType'], 'source': source}
            print('VERIFIED ' + sha[:24] + ' ' + source, flush=True)
    for base, mtp in [('4b-q4_K_M', '4b-mtp-q4_K_M'), ('4b-q8_0', '4b-mtp-q8_0')]:
        def model(m):
            return next(x['digest'] for x in m['layers'] if x['mediaType'] == 'application/vnd.ollama.image.model')
        assert model(manifests[base]) == model(manifests[mtp]), 'MTP pair has different target weights'
    (ROOT / 'assets.json').write_text(json.dumps({'created_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'manifests': manifests, 'assets': assets}, indent=2))
    print('ASSETS_READY', flush=True)

if __name__ == '__main__':
    main()
