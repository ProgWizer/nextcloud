"""Real TCP relay/NAT acceptance in a disposable, network-none container only.

No Telegram server, credentials, Docker socket, host network or working volume
is used. Run with the optional egress image and container-only NET_ADMIN.
"""
import base64
import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading

sys.path.insert(0, '/opt/telegram-egress')
import egress_runtime as runtime
import egress_transport as proxy

TARGET = '203.0.113.7'
USER = 'fixture_USER_ONLY'
PASSWORD = 'fixture$#p\\"ass'
PAYLOAD = b'synthetic-egress-only'


class FakeProxy:
    def __init__(self, protocol):
        self.protocol = protocol
        self.allow = True
        self.targets = []
        self.errors = []
        self.authenticated = 0
        self.events = []
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(20)
        self.listener.settimeout(.2)
        self.port = self.listener.getsockname()[1]
        self.stopped = threading.Event()
        self.worker = threading.Thread(target=self.serve, daemon=True)
        self.worker.start()

    def serve(self):
        while not self.stopped.is_set():
            try:
                stream, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                with stream:
                    stream.settimeout(12)
                    self.handle(stream)
            except (ConnectionError, socket.timeout):
                pass
            except Exception as exc:
                self.errors.append(type(exc).__name__)

    def handle(self, stream):
        self.events.append('accepted')
        if self.protocol == 'socks5':
            version, count = proxy.exact(stream, 2)
            methods = proxy.exact(stream, count)
            self.events.append({'greeting': version, 'methods': list(methods)})
            assert version == 5 and 2 in methods
            stream.sendall(b'\x05\x02')
            version, count = proxy.exact(stream, 2)
            username = proxy.exact(stream, count).decode()
            password = proxy.exact(stream, proxy.exact(stream, 1)[0]).decode()
            allowed = self.allow and version == 1 and (username, password) == (USER, PASSWORD)
            self.events.append({'auth_version': version, 'username_matches': username == USER,
                                'password_matches': password == PASSWORD, 'allowed': allowed})
            stream.sendall(b'\x01\x00' if allowed else b'\x01\x01')
            if not allowed:
                return
            self.authenticated += 1
            assert proxy.exact(stream, 4) == b'\x05\x01\x00\x01'
            target = str(ipaddress.IPv4Address(proxy.exact(stream, 4)))
            port = int.from_bytes(proxy.exact(stream, 2), 'big')
            stream.sendall(b'\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x01')
        else:
            header = b''
            while not header.endswith(b'\r\n\r\n'):
                assert len(header) < 8192
                header += proxy.exact(stream, 1)
            lines = header.split(b'\r\n')
            verb, destination, _ = lines[0].split()
            assert verb == b'CONNECT'
            target, port = destination.decode().rsplit(':', 1)
            port = int(port)
            # Header name and auth scheme are case-insensitive; encoded value is not.
            auth = next((line.split(b':', 1)[1].strip() for line in lines[1:]
                         if line.lower().startswith(b'proxy-authorization:')), b'')
            allowed = self.allow and auth == b'Basic ' + base64.b64encode((USER + ':' + PASSWORD).encode())
            self.events.append({'http_request': True, 'auth_present': bool(auth), 'allowed': allowed})
            if not allowed:
                stream.sendall(b'HTTP/1.1 407 Authentication Required\r\n'
                               b'Proxy-Authenticate: Basic realm="fixture"\r\n'
                               b'Content-Length: 0\r\nConnection: close\r\n\r\n')
                return
            self.authenticated += 1
            stream.sendall(b'HTTP/1.1 200 Connection established\r\nProxy-Agent: fixture\r\n\r\n')
        assert (target, port) == (TARGET, 443)
        self.targets.append((target, port))
        data = proxy.exact(stream, len(PAYLOAD))
        assert data == PAYLOAD
        stream.sendall(data)

    def close(self):
        self.stopped.set()
        self.listener.close()
        self.worker.join(15)
        assert not self.worker.is_alive()
        assert not self.errors, (self.protocol, self.errors, self.events)


def client(address, *, succeeds):
    code = '''import socket,sys
try:
    with socket.create_connection((sys.argv[1],443),timeout=8) as stream:
        stream.settimeout(8)
        stream.sendall(b'synthetic-egress-only')
        stream.shutdown(socket.SHUT_WR)
        assert stream.recv(128)==b'synthetic-egress-only'
except Exception as exc:
    print(type(exc).__name__)
    raise SystemExit(1)
'''
    result = subprocess.run([sys.executable, '-c', code, address], user=101, group=101,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    assert (result.returncode == 0) == succeeds, result.stdout.decode().strip()


def verify(protocol, directory):
    fixture = FakeProxy(protocol)
    relay = None
    try:
        path = directory / (protocol + '.json')
        path.write_text(json.dumps({'type': protocol, 'host': '127.0.0.1', 'port': fixture.port,
                                   'username': USER, 'password': PASSWORD}))
        path.chmod(0o600)
        code = "import sys;from pathlib import Path;sys.path.insert(0,'/opt/telegram-egress');import egress_relay;egress_relay.main(Path(sys.argv[1]))"
        relay = subprocess.Popen(['python3','-c',code,str(path)],start_new_session=True,
                                 stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        runtime.listening(relay)
        runtime.install_nat('127.0.0.1')
        client(TARGET, succeeds=True)
        client('127.0.0.2',succeeds=True)
        assert fixture.authenticated >= 1 and fixture.targets == [(TARGET, 443)]
        fixture.allow = False
        client(TARGET, succeeds=False)
        # A listener at the actual destination would accept a direct fallback.
        assert len(fixture.targets) == 1
        runtime.stop(relay,3)
        client(TARGET,succeeds=False)
    finally:
        runtime.stop(relay, 3)
        fixture.close()


def main():
    assert sys.platform == 'linux' and os.geteuid() == 0
    # Refuse to run when an external interface exists, even if called manually.
    assert {path.name for path in Path('/sys/class/net').iterdir()} == {'lo'}
    subprocess.run(['ip', 'address', 'add', TARGET + '/32', 'dev', 'lo'], check=True)
    direct = socket.socket()
    direct.bind((TARGET, 443))
    direct.listen(5)
    direct.settimeout(.2)
    private = socket.socket()
    private.bind(('127.0.0.2',443))
    private.listen(5)
    private.settimeout(15)
    errors = []
    def private_echo():
        try:
            for _ in range(2):
                stream,_ = private.accept()
                with stream:
                    stream.settimeout(5)
                    assert proxy.exact(stream,len(PAYLOAD))==PAYLOAD
                    stream.sendall(PAYLOAD)
        except Exception as exc:errors.append(type(exc).__name__)
    worker = threading.Thread(target=private_echo,daemon=True)
    worker.start()
    with direct,private,tempfile.TemporaryDirectory(prefix='synthetic-egress-') as folder:
        for protocol in ('socks5', 'http-connect'):
            verify(protocol, Path(folder))
        worker.join(6)
        assert not worker.is_alive() and not errors, errors
        # Neither successful tunnels nor rejected auth reached the destination.
        try:
            connection, _ = direct.accept()
        except socket.timeout:
            pass
        else:
            connection.close()
            raise AssertionError('Unexpected direct connection')
    print(json.dumps({'socks5': 'passed', 'http_connect': 'passed',
                      'literal_credentials': 'passed', 'authentication_rejection': 'passed',
                      'transparent_tcp': 'passed', 'no_direct_fallback': 'passed',
                      'tcp_half_close': 'passed','private_destination_bypass':'passed',
                      'external_network': False, 'live_services_changed': False}))


if __name__ == '__main__':
    main()
