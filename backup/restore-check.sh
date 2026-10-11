#!/usr/bin/env bash
# Restore into a new directory on an otherwise empty Docker host.
set -euo pipefail
umask 077
service_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
archive=''; checksum=''; identity=''; images=''; sidecar=''; target=''
image="${RESTORE_HELPER_IMAGE:-meeting-backup:restore-check}"
while (($#)); do
  case "$1" in
    --archive|--sha256|--identity|--images|--sidecar|--target|--image)
      (($# >= 2)) || { echo 'Missing argument value' >&2; exit 2; }
      case "$1" in
        --archive) archive="$2";; --sha256) checksum="$2";; --identity) identity="$2";;
        --images) images="$2";; --sidecar) sidecar="$2";; --target) target="$2";; --image) image="$2";;
      esac
      shift 2;;
    *) echo 'Unknown restore argument' >&2; exit 2;;
  esac
done
[[ "$checksum" =~ ^[0-9a-f]{64}$ ]] || { echo 'Trusted SHA256 is required' >&2; exit 2; }
for path in "$archive" "$identity"; do
  [[ "$path" = /* && -f "$path" && ! -L "$path" ]] || { echo 'Invalid input file' >&2; exit 2; }
done
[[ "$images" = /* && -d "$images" && ! -L "$images" ]] || { echo 'Runtime images directory is required' >&2; exit 2; }
[[ "$(stat -c '%a' -- "$identity")" = 600 ]] || { echo 'Identity permissions must be 600' >&2; exit 2; }
[[ "$target" = /*/backups/restore-check-* && ! -e "$target" && ! -L "$target" ]] || {
  echo 'A new absolute backups/restore-check-* directory is required' >&2; exit 2;
}
[[ "$(realpath -m -- "$target")" = "$target" ]] || { echo 'Restore target must be a canonical path' >&2; exit 2; }
if [[ -n "$sidecar" ]]; then
  [[ "$sidecar" = /* && -f "$sidecar" && ! -L "$sidecar" ]] || { echo 'Invalid legacy sidecar' >&2; exit 2; }
fi
[[ "$(sha256sum -- "$archive" | cut -d ' ' -f 1)" = "$checksum" ]] || { echo 'Archive checksum mismatch' >&2; exit 1; }
[[ -z "$(docker ps -q)" ]] || { echo 'Use an otherwise empty Docker engine' >&2; exit 1; }
if ! docker image inspect "$image" >/dev/null 2>&1; then docker build --tag "$image" "$service_dir"; fi
mkdir -p -- "$(dirname -- "$target")"
mkdir -m 700 -- "$target"
args=(run --rm --network none --memory 768m --cpus 1
  --mount type=bind,src=/var/run/docker.sock,dst=/var/run/docker.sock
  --mount "type=bind,src=$archive,dst=/archive/backup.age,readonly"
  --mount "type=bind,src=$identity,dst=/run/identity,readonly"
  --mount "type=bind,src=$images,dst=/runtime-images,readonly"
  --mount "type=bind,src=$target,dst=/restore"
  -e "RESTORE_ARCHIVE_SHA256=$checksum" -e "RESTORE_HOST_DIRECTORY=$target")
if [[ -n "$sidecar" ]]; then
  args+=(--mount "type=bind,src=$sidecar,dst=/archive/runtime-images.json,readonly")
fi
docker "${args[@]}" --entrypoint python3 "$image" /app/restore_check.py
echo "Restore proof: $target/verification.json"
