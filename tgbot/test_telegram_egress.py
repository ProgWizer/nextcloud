"""Actual loopback proxy handshakes with only synthetic credentials/payloads."""
import base64
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest

spec = importlib.util.spec_from_file_location('egress_transport',Path(__file__).resolve().parents[1]/'telegram-api/egress/egress_transport.py')
proxy = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = proxy
spec.loader.exec_module(proxy)


class ProxyTests(unittest.TestCase):
    def config(self,protocol,port):
        return proxy.parse_config({'type':protocol,'host':'127.0.0.1','port':port,
            'username':'fixture_USER_ONLY','password':'fixture$#p\\"ass'})

    def server(self,handler):
        listener = socket.socket()
        listener.bind(('127.0.0.1',0))
        listener.listen(1)
        listener.settimeout(5)
        errors = []
        def serve():
            try:
                with listener:
                    stream,_ = listener.accept()
                    with stream:
                        stream.settimeout(3)
                        handler(stream)
            except Exception as exc:errors.append(exc)
        worker = threading.Thread(target=serve,daemon=True)
        worker.start()
        def cleanup():
            worker.join(timeout=6)
            self.assertFalse(worker.is_alive())
            if errors:raise errors[0]
        self.addCleanup(cleanup)
        return listener.getsockname()[1]

    def socks(self,stream,*,auth=True,short=False):
        self.assertEqual(proxy.exact(stream,3),b'\x05\x01\x02')
        stream.sendall(b'\x05\x02')
        version,length = proxy.exact(stream,2)
        self.assertEqual(version,1)
        username = proxy.exact(stream,length).decode()
        password = proxy.exact(stream,proxy.exact(stream,1)[0]).decode()
        self.assertEqual(username,'fixture_USER_ONLY')
        self.assertEqual(password,'fixture$#p\\"ass')
        stream.sendall(b'\x01\x00' if auth else b'\x01\x01')
        if not auth:return
        self.assertEqual(proxy.exact(stream,4),b'\x05\x01\x00\x03')
        self.assertEqual(proxy.exact(stream,proxy.exact(stream,1)[0]),b'api.telegram.org')
        self.assertEqual(int.from_bytes(proxy.exact(stream,2),'big'),443)
        if short:
            stream.sendall(b'\x05')
            return
        stream.sendall(b'\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x01sentinel')

    def http(self,stream,*,code=200,large=False):
        header = b''
        while not header.endswith(b'\r\n\r\n'):header += proxy.exact(stream,1)
        self.assertTrue(header.startswith(b'CONNECT api.telegram.org:443 HTTP/1.1\r\n'))
        auth = base64.b64encode(b'fixture_USER_ONLY:fixture$#p\\"ass')
        self.assertIn(b'Proxy-Authorization: Basic '+auth+b'\r\n',header)
        if large:
            try:stream.sendall(b'X'*8200)
            except OSError:pass
            return
        stream.sendall(('HTTP/1.1 '+str(code)+' Result\r\nContent-Length: 0\r\n\r\n').encode()+b'sentinel')

    def test_socks_user_auth_and_remote_dns_preserve_first_tunnel_bytes(self):
        port = self.server(self.socks)
        with proxy.connect_tunnel(self.config('socks5',port),'127.0.0.1','api.telegram.org',443) as stream:
            self.assertEqual(proxy.exact(stream,8),b'sentinel')

    def test_http_connect_user_auth_preserves_first_tunnel_bytes(self):
        port = self.server(self.http)
        with proxy.connect_tunnel(self.config('http-connect',port),'127.0.0.1','api.telegram.org',443) as stream:
            self.assertEqual(proxy.exact(stream,8),b'sentinel')

    def test_socks_auth_failure_does_not_fall_back_to_anonymous(self):
        port = self.server(lambda stream:self.socks(stream,auth=False))
        with self.assertRaises(proxy.ProxyAuthError):
            proxy.connect_tunnel(self.config('socks5',port),'127.0.0.1','api.telegram.org',443)

    def test_http_407_does_not_expose_credentials_or_response_body(self):
        port = self.server(lambda stream:self.http(stream,code=407))
        with self.assertRaises(proxy.ProxyAuthError) as caught:
            proxy.connect_tunnel(self.config('http-connect',port),'127.0.0.1','api.telegram.org',443)
        self.assertNotIn('fixture',str(caught.exception))
        self.assertNotIn('sentinel',str(caught.exception))

    def test_short_socks_reply_fails_closed(self):
        port = self.server(lambda stream:self.socks(stream,short=True))
        with self.assertRaises(proxy.ProxyError):
            proxy.connect_tunnel(self.config('socks5',port),'127.0.0.1','api.telegram.org',443)

    def test_oversized_http_headers_fail_closed(self):
        port = self.server(lambda stream:self.http(stream,large=True))
        with self.assertRaises(proxy.ProxyError):
            proxy.connect_tunnel(self.config('http-connect',port),'127.0.0.1','api.telegram.org',443)

    def test_strict_config_does_not_accept_injected_fields_or_control_characters(self):
        base = {'type':'socks5','host':'127.0.0.1','port':1080,'username':'user','password':'pass'}
        for change in ({'type':'unknown'},{'port':True},{'host':'proxy\r\nInjected: yes'},
                       {'password':'pass\nnext'},{'username':''},{'password':'x'*256},{'unexpected':'secret'}):
            with self.subTest(change=change),self.assertRaises(proxy.ProxyError):
                proxy.parse_config({**base,**change})

    def test_config_repr_and_generated_command_rules_do_not_disclose_credentials(self):
        value = self.config('socks5',1080)
        self.assertNotIn(value.username,repr(value))
        self.assertNotIn(value.password,repr(value))
        rules = json.dumps(proxy.chain_rules('192.0.2.1'))
        self.assertNotIn(value.username,rules)
        self.assertNotIn(value.password,rules)
        self.assertIn('30000',rules)
        self.assertIn('192.168.0.0/16',rules)

    def test_private_regular_config_file_is_required_on_linux(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'proxy.json'
            path.write_text(json.dumps({'type':'http-connect','host':'127.0.0.1','port':3128}))
            path.chmod(0o600)
            self.assertEqual(proxy.load_config(path).port,3128)
            if os.name=='posix':
                path.chmod(0o644)
                with self.assertRaises(proxy.ProxyError):proxy.load_config(path)

    def test_private_json_preserves_special_characters_literally(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'proxy.json'
            path.write_text(json.dumps({'type':'socks5','host':'127.0.0.1','port':1080,
                'username':'fixture_USER_ONLY','password':'fixture$#p\\"ass'}))
            path.chmod(0o600)
            self.assertEqual(proxy.load_config(path),self.config('socks5',1080))
