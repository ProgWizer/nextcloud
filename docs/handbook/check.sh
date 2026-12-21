#!/bin/sh
# Read-only checks. No transcript text, account details or environment values.
set -eu
for service in $(docker compose config --services)
do
    service=$(docker compose ps -q "$service")
    test -n "$service"
    docker inspect -f '{{.Name}} {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}no-healthcheck{{end}} {{.Image}}' "$service"
done
df -h /
docker compose exec -T dashboard python -c "import urllib.request; print('Web HTTP',urllib.request.urlopen('http://127.0.0.1:8099/health',timeout=3).status)"
docker compose exec -T core python - <<'PY'
import sqlite3
from pathlib import Path
for path, tables in [('/state/reviews.sqlite3', ('telemost_jobs','media_jobs')),('/web-state/commands.sqlite3',('commands',))]:
    with sqlite3.connect('file:'+path+'?mode=ro',uri=True,timeout=5) as db:
        for table in tables:
            rows=db.execute('SELECT state, COUNT(*) FROM '+table+' GROUP BY state').fetchall()
            print(table,dict(rows))
        if 'media_jobs' in tables:
            print('generating', db.execute("SELECT COUNT(*) FROM materials WHERE generation_state='generating'").fetchone()[0])
print('Router file present:',Path('/app/meeting_capture.py').is_file())
PY
