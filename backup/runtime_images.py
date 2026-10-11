"""Authenticated portable Docker images, cached once per image and age recipient."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

IMAGE_ID=re.compile(r'sha256:[0-9a-f]{64}')
EXPORT_VERSION=2

def cache_name(image,recipient_hash):
    return image.split(':')[1]+'.'+recipient_hash[:16]+'.oci-v2.tar.gz.age'

def command(args,timeout=60,**kwargs):
    result=subprocess.run(args,capture_output=True,timeout=timeout,**kwargs)
    if result.returncode: raise RuntimeError('Runtime image command failed: '+args[0])
    return result.stdout

def digest(path):
    result=hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda:stream.read(1024*1024),b''):result.update(chunk)
    return result.hexdigest()

def valid_image(image):
    if not isinstance(image,str) or not IMAGE_ID.fullmatch(image):
        raise RuntimeError('Invalid Docker image ID')
    return image

def encrypt_image(image,recipient,destination):
    """Only image layers travel through this stream; no mounted service state."""
    processes=[]
    try:
        with destination.open('xb') as output, tempfile.TemporaryFile() as errors:
            destination.chmod(0o600)
            # Docker 29 identifies a multi-platform image by its OCI index. Filtering
            # --platform replaces that index, so the saved ID cannot be recovered.
            saved=subprocess.Popen(['docker','image','save',image],
                stdout=subprocess.PIPE,stderr=errors);processes.append(saved)
            compressed=subprocess.Popen(['gzip','-1','-n'],stdin=saved.stdout,
                stdout=subprocess.PIPE,stderr=errors);processes.append(compressed);saved.stdout.close()
            encrypted=subprocess.Popen(['age','--recipient',recipient],stdin=compressed.stdout,
                stdout=output,stderr=errors);processes.append(encrypted);compressed.stdout.close()
            encrypted.wait(timeout=3600);compressed.wait(timeout=30);saved.wait(timeout=30)
            if any(p.returncode for p in processes):raise RuntimeError('Runtime image export failed')
            output.flush();os.fsync(output.fileno())
    except BaseException:
        for p in reversed(processes):
            if p.poll() is None:p.kill()
        for p in processes:p.wait()
        if destination.is_file():destination.unlink()
        raise

def ensure_images(images,recipient,out,minimum_free):
    cache=out/'runtime-images';cache.mkdir(mode=0o700,exist_ok=True)
    if cache.is_symlink():raise RuntimeError('Image cache cannot be a symlink')
    recipient_hash=hashlib.sha256(recipient.encode()).hexdigest()
    references={}
    for image in sorted(set(images.values())):
        valid_image(image)
        name=cache_name(image,recipient_hash)
        archive=cache/name;metadata=archive.with_suffix('.json')
        partial=cache/(name+'.partial');pending=metadata.with_suffix('.json.new')
        if any(p.is_symlink() for p in [archive,metadata,partial,pending]):
            raise RuntimeError('Unsafe image cache path')
        if pending.is_file() and not metadata.exists():
            completed=json.loads(pending.read_text())
            candidate=archive if archive.is_file() else partial
            if (completed.get('export_version')!=EXPORT_VERSION
                    or completed.get('image')!=image or completed.get('recipient_sha256')!=recipient_hash
                    or completed.get('archive')!='runtime-images/'+name or not candidate.is_file()
                    or candidate.stat().st_size!=completed.get('bytes') or digest(candidate)!=completed.get('sha256')):
                raise RuntimeError('Interrupted image finalization failed integrity check')
            if candidate==partial:os.replace(partial,archive)
            os.replace(pending,metadata)
        elif partial.exists() and not archive.exists() and not metadata.exists() and not pending.exists():
            # This is our incomplete export, not a completed owner backup. The caller
            # holds the common lock, so no exporter can still be writing it.
            if not partial.is_file():raise RuntimeError('Invalid interrupted export path')
            partial.unlink()
        if archive.exists() or metadata.exists():
            if not archive.is_file() or not metadata.is_file():
                raise RuntimeError('Incomplete image cache requires inspection')
            reference=json.loads(metadata.read_text())
            if (reference.get('export_version')!=EXPORT_VERSION
                    or reference.get('image')!=image or reference.get('recipient_sha256')!=recipient_hash
                    or reference.get('archive')!='runtime-images/'+name
                    or archive.stat().st_size!=reference.get('bytes')
                    or digest(archive)!=reference.get('sha256')):
                raise RuntimeError('Runtime image cache integrity failed')
        else:
            info=json.loads(command(['docker','image','inspect',image]))[0]
            if info['Id']!=image or info.get('Architecture')!='amd64':
                raise RuntimeError('Unsupported runtime image architecture')
            maximum=info['Size']*102//100+64*1024**2
            if shutil.disk_usage(out).free<minimum_free+maximum:
                raise RuntimeError('Insufficient space for runtime image cache')
            if partial.exists() or partial.is_symlink():
                raise RuntimeError('Interrupted image export requires inspection')
            encrypt_image(image,recipient,partial)
            reference={'image':image,'archive':'runtime-images/'+name,
                'bytes':partial.stat().st_size,'sha256':digest(partial),'recipient_sha256':recipient_hash,
                'export_version':EXPORT_VERSION,
                'format':'docker image save (complete local OCI index), gzip, age v1.3.2'}
            temporary=pending
            temporary.write_text(json.dumps(reference,indent=2));temporary.chmod(0o600)
            os.replace(partial,archive);os.replace(temporary,metadata)
        references[image]=reference
    return {role:references[valid_image(image)] for role,image in images.items()}

def artifact_path(reference,folder):
    rel=Path(reference['archive'])
    if len(rel.parts)!=2 or rel.parts[0]!='runtime-images' or not rel.name.endswith('.tar.gz.age'):
        raise RuntimeError('Invalid runtime archive path')
    image=valid_image(reference['image'])
    if not rel.name.startswith(image.split(':')[1]+'.'):
        raise RuntimeError('Runtime archive does not match its image')
    path=folder/rel.name
    if path.is_symlink() or not path.is_file() or path.resolve().parent!=folder.resolve():
        raise RuntimeError('Missing or unsafe runtime archive')
    if path.stat().st_size!=reference['bytes'] or digest(path)!=reference['sha256']:
        raise RuntimeError('Runtime archive checksum mismatch')
    return path

def load_images(references,folder,identity,work):
    unique={valid_image(ref['image']):ref for ref in references.values()}
    # Validate every required artifact before importing any image.
    paths={image:artifact_path(ref,folder) for image,ref in unique.items()}
    missing=[image for image in unique if subprocess.run(['docker','image','inspect',image],
        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode]
    if not missing:return {'imported':0,'archives_verified':len(paths)}
    # Loading tags from a saved image must not overwrite a running installation.
    active=command(['docker','ps','--format','{{.ID}}']).decode().splitlines()
    own=os.environ.get('HOSTNAME','')
    if any(not own.startswith(container) for container in active):
        raise RuntimeError('Runtime import requires an otherwise empty Docker engine')
    for image in missing:
        plain=work/('runtime-'+image.split(':')[1]+'.tar.gz')
        if plain.exists() or plain.is_symlink():raise RuntimeError('Runtime plaintext target already exists')
        try:
            with plain.open('xb') as output:
                plain.chmod(0o600)
                decrypted=subprocess.run(['age','-d','-i',str(identity),str(paths[image])],
                    stdout=output,stderr=subprocess.PIPE,timeout=900)
            if decrypted.returncode:raise RuntimeError('Runtime archive authentication failed')
            # Only fully authenticated content is offered to Docker.
            command(['docker','image','load','--input',str(plain)],timeout=900)
            info=json.loads(command(['docker','image','inspect',image]))[0]
            if info['Id']!=image:raise RuntimeError('Restored runtime image ID mismatch')
        finally:
            if plain.is_file():plain.unlink()
    return {'imported':len(missing),'archives_verified':len(paths)}
