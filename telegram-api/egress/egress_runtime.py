"""Start a proxy-routed Local Bot API inside its own container network namespace."""
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

from egress_transport import CHAIN,LOCAL_PORT,ProxyError,chain_rules,load_config,probe_telegram,resolve_ipv4

RUNTIME = Path('/run/telegram-egress')
SECRET = Path('/run/secrets/telegram-egress.json')


def iptables(*args,check=True):
    result = subprocess.run(['iptables','-w','-t','nat',*args],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    if check and result.returncode:raise ProxyError('Container proxy rules could not be installed')
    return result.returncode


def install_nat(address):
    if iptables('-N',CHAIN,check=False):iptables('-L',CHAIN,'-n')
    iptables('-F',CHAIN)
    for rule in chain_rules(address):iptables('-A',CHAIN,*rule)
    if iptables('-C','OUTPUT','-p','tcp','-j',CHAIN,check=False):
        iptables('-I','OUTPUT','1','-p','tcp','-j',CHAIN)


def listening(process):
    for _ in range(50):
        if process.poll() is not None:raise ProxyError('Proxy relay exited before readiness')
        for line in Path('/proc/net/tcp').read_text().splitlines()[1:]:
            fields = line.split()
            if fields[1]=='0100007F:'+format(LOCAL_PORT,'04X') and fields[3]=='0A':return
        time.sleep(.1)
    raise ProxyError('Proxy relay did not become ready')


def stop(process,seconds):
    if process is None or process.poll() is not None:return
    try:os.killpg(process.pid,signal.SIGTERM)
    except ProcessLookupError:return
    try:process.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        try:os.killpg(process.pid,signal.SIGKILL)
        except ProcessLookupError:pass
        process.wait(timeout=3)


def main():
    relay = api = None
    lock = None
    shutdown = threading.Event()
    signal.signal(signal.SIGTERM,lambda *_:shutdown.set())
    signal.signal(signal.SIGINT,lambda *_:shutdown.set())
    try:
        if os.geteuid()!=0 or os.getenv('TELEGRAM_EGRESS_REQUIRED')!='1':
            raise ProxyError('Explicit container proxy configuration is required')
        RUNTIME.mkdir(mode=0o700,parents=True,exist_ok=True)
        lock = (RUNTIME/'owner.lock').open('a')
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        config = load_config(SECRET)
        address = resolve_ipv4(config)
        probe_telegram(config,address)
        if shutdown.is_set():return 0
        relay = subprocess.Popen(['python3','/opt/telegram-egress/egress_relay.py'],start_new_session=True,
                                 stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        listening(relay)
        install_nat(address)
        if shutdown.is_set():return 0
        command = sys.argv[1:] or ['/docker-entrypoint.sh']
        if command[0]!='/docker-entrypoint.sh':raise ProxyError('Unexpected Local Bot API entrypoint')
        api = subprocess.Popen(command,start_new_session=True)
        print(json.dumps({'telegram_egress_ready':True,'proxy_type':config.protocol,
                          'host_routing_changed':False}),flush=True)
        while not shutdown.wait(.25):
            if relay.poll() is not None:raise ProxyError('Proxy relay stopped')
            if api.poll() is not None:return api.returncode if api.returncode else 1
        return 0
    except Exception as exc:
        print(json.dumps({'telegram_egress_ready':False,'error_class':type(exc).__name__}),file=sys.stderr,flush=True)
        return 1
    finally:
        # Preserve TDLib's graceful flush window. Never remove routing while the
        # API could still send packets, including when the relay has failed.
        stop(api,45)
        stop(relay,5)
        if lock is not None:lock.close()


def probe_main():
    """Read-only reachability check before replacing the existing API service."""
    try:
        config = load_config(SECRET)
        probe_telegram(config,resolve_ipv4(config))
        print(json.dumps({'telegram_proxy_probe':True,'proxy_type':config.protocol}),flush=True)
        return 0
    except Exception as exc:
        print(json.dumps({'telegram_proxy_probe':False,'error_class':type(exc).__name__}),
              file=sys.stderr,flush=True)
        return 1


if __name__=='__main__':
    raise SystemExit(probe_main() if sys.argv[1:]==['--probe'] else main())
