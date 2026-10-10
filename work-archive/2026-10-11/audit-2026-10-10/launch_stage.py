import json
import subprocess
from pathlib import Path
ops=Path('/root/tgbot-logic-fixes-20261010')
ops.mkdir(exist_ok=True,mode=0o700)
with (ops/'stage.log').open('w') as log:
    process=subprocess.Popen(['python3','/tmp/stage-logic-fix.py'],stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
(ops/'stage.pid').write_text(str(process.pid))
print(json.dumps({'pid':process.pid,'log':str(ops/'stage.log')}))
