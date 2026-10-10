"""Ephemeral authenticated SSH worker. Credentials are read without echo, never saved."""
import getpass
import json
import sys
import paramiko

client = paramiko.SSHClient()
client.load_system_host_keys()
client.set_missing_host_key_policy(paramiko.RejectPolicy())
password = getpass.getpass("SSH password: ")
client.connect("13.140.94.101", username="root", password=password,
               allow_agent=False, look_for_keys=False, timeout=15, banner_timeout=15)
del password
client.get_transport().set_keepalive(30)
print("WORKER_READY", flush=True)
try:
    for line in sys.stdin:
        try:
            request = json.loads(line)
            if request["op"] == "close":
                break
            if request["op"] == "upload":
                with client.open_sftp() as sftp:
                    sftp.put(request["local"], request["remote"])
                print("UPLOADED " + request["remote"], flush=True)
            elif request["op"] == "download":
                with client.open_sftp() as sftp:
                    sftp.get(request["remote"], request["local"])
                print("DOWNLOADED " + request["remote"], flush=True)
            elif request["op"] == "run":
                _, stdout, stderr = client.exec_command(request["command"], timeout=request.get("timeout", 60))
                channel = stdout.channel
                import time
                while not channel.exit_status_ready() or channel.recv_ready() or channel.recv_stderr_ready():
                    if channel.recv_ready():
                        print(channel.recv(65536).decode("utf-8", "replace"), end="", flush=True)
                    if channel.recv_stderr_ready():
                        print(channel.recv_stderr(65536).decode("utf-8", "replace"), end="", flush=True)
                    time.sleep(0.05)
                print("\nREMOTE_EXIT=" + str(channel.recv_exit_status()), flush=True)
            else:
                raise ValueError("Unknown operation")
        except Exception as exc:
            print("WORKER_ERROR " + type(exc).__name__ + ": " + str(exc), flush=True)
        print("WORKER_READY", flush=True)
finally:
    client.close()
