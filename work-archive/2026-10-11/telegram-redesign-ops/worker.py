"""SSH operations using the owner's existing host credential, never echoed or saved."""
import json
import re
import sys
import time
from pathlib import Path

import paramiko


# Authentication is provided locally through SSH agent/keys or an environment variable.
import os
client = paramiko.SSHClient()
client.load_system_host_keys()
client.set_missing_host_key_policy(paramiko.RejectPolicy())
client.connect(os.getenv('TRANSCRIBER_SSH_HOST', '13.140.94.101'),
               username=os.getenv('TRANSCRIBER_SSH_USER', 'root'),
               password=os.getenv('TRANSCRIBER_SSH_PASSWORD'),
               allow_agent=True, look_for_keys=True, timeout=15, banner_timeout=15)
client.get_transport().set_keepalive(30)
print('WORKER_READY', flush=True)
try:
    for line in sys.stdin:
        request = json.loads(line)
        if request['op'] == 'close':
            break
        try:
            if request['op'] in {'upload', 'download'}:
                with client.open_sftp() as sftp:
                    if request['op'] == 'upload':
                        sftp.put(request['local'], request['remote'])
                    else:
                        sftp.get(request['remote'], request['local'])
                print('TRANSFER_COMPLETE', flush=True)
            elif request['op'] == 'run':
                _, stdout, stderr = client.exec_command(request['command'], timeout=request.get('timeout', 60))
                channel = stdout.channel
                while not channel.exit_status_ready() or channel.recv_ready() or channel.recv_stderr_ready():
                    if channel.recv_ready():
                        print(channel.recv(65536).decode('utf-8', 'replace'), end='', flush=True)
                    if channel.recv_stderr_ready():
                        print(channel.recv_stderr(65536).decode('utf-8', 'replace'), end='', flush=True)
                    time.sleep(0.05)
                print('\nREMOTE_EXIT=' + str(channel.recv_exit_status()), flush=True)
        except Exception as exc:
            print('WORKER_ERROR ' + type(exc).__name__, flush=True)
        print('WORKER_READY', flush=True)
finally:
    client.close()
