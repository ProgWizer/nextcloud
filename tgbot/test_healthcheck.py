"""Actual loopback TLS checks, including private trust and certificate names."""
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import asyncio
import os
from pathlib import Path
import socket
import ssl
import tempfile
import threading
import unittest
from unittest.mock import patch

import aiohttp

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

import healthcheck
import identity
import nextcloud_objects


class NextcloudHealthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        folder = Path(cls.folder.name)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "nextcloud-health.test")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=1))
                .not_valid_after(now+timedelta(days=1))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName("nextcloud-health.test")]), critical=False)
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .sign(key, hashes.SHA256()))
        cls.ca = folder/"ca.pem"
        cls.ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        secret = folder/"server.key"
        secret.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                             serialization.NoEncryption()))
        cls.requests = []
        cls.reply_status, cls.reply_body = 200, b'{"installed":true,"maintenance":false}'

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                cls.requests.append(self.path)
                self.send_response(cls.reply_status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Location", "/should-never-be-followed")
                self.send_header("Content-Length", str(len(cls.reply_body)))
                self.end_headers()
                self.wfile.write(cls.reply_body)

            def log_message(self, *_):
                pass

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(cls.ca), str(secret))
        cls.server.socket = ctx.wrap_socket(cls.server.socket, server_side=True)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "https://127.0.0.1:"+str(cls.server.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=3)
        cls.folder.cleanup()

    def setUp(self):
        type(self).reply_status, type(self).reply_body = 200, b'{"installed":true,"maintenance":false}'
        self.requests.clear()
        self.env = patch.dict(os.environ, {"NEXTCLOUD_BASE_URL": self.base, "NEXTCLOUD_PUBLIC_URL": self.base,
                                          "NEXTCLOUD_CA_FILE": str(self.ca),
                                          "NEXTCLOUD_TLS_SERVER_NAME": "nextcloud-health.test",
                                          "NEXTCLOUD_PERSONAL_PRIVATE_TLS": "0"})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_private_ca_and_explicit_name_work_when_connecting_by_ip(self):
        healthcheck._check_nextcloud()
        self.assertEqual(self.requests, ["/status.php"])

    def test_wrong_certificate_name_is_rejected(self):
        os.environ["NEXTCLOUD_TLS_SERVER_NAME"] = "other.test"
        with self.assertRaises(RuntimeError):
            healthcheck._check_nextcloud()
        self.assertEqual(self.requests, [])

    def test_unknown_ca_is_rejected(self):
        os.environ["NEXTCLOUD_CA_FILE"] = ""
        with self.assertRaises(RuntimeError):
            healthcheck._check_nextcloud()
        self.assertEqual(self.requests, [])

    def test_personal_tls_does_not_accept_internal_name_for_public_ip(self):
        with self.assertRaises(aiohttp.ClientConnectorCertificateError):
            asyncio.run(identity.request_json("GET", self.base + "/status.php"))
        self.assertEqual(self.requests, [])
        healthcheck._check_nextcloud()
        self.assertEqual(self.requests, ["/status.php"])

    def test_personal_requests_use_the_public_name_even_with_a_different_internal_override(self):
        public_name = "nextcloud-health.test"
        public = f"https://{public_name}:{self.server.server_port}"
        os.environ["NEXTCLOUD_PUBLIC_URL"] = public
        os.environ["NEXTCLOUD_TLS_SERVER_NAME"] = "internal-only.test"
        os.environ["NEXTCLOUD_PERSONAL_PRIVATE_TLS"] = "1"
        original = socket.getaddrinfo

        def lookup(host, *args, **kwargs):
            return original("127.0.0.1" if host == public_name else host, *args, **kwargs)

        account = identity.Credentials(public, "fixture", "fixture", "fixture-password")
        with patch("socket.getaddrinfo", side_effect=lookup), patch("identity.credentials", return_value=account):
            result = asyncio.run(identity.request_json("GET", public + "/login-test"))
            self.assertTrue(result["installed"])
            with identity.acting_as(1001):
                result = asyncio.run(nextcloud_objects._json("GET", "/objects-test"))
            self.assertTrue(result["installed"])
        self.assertEqual(self.requests, ["/login-test", "/objects-test"])

    def test_opted_in_private_endpoint_uses_the_verified_name_for_personal_access(self):
        os.environ["NEXTCLOUD_PERSONAL_PRIVATE_TLS"] = "1"
        account = identity.Credentials(self.base, "fixture", "fixture", "fixture-password")
        self.assertTrue(asyncio.run(identity.request_json("GET", self.base + "/login-test"))["installed"])
        with patch("identity.credentials", return_value=account), identity.acting_as(1001):
            self.assertTrue(asyncio.run(nextcloud_objects._json("GET", "/objects-test"))["installed"])
        os.environ["NEXTCLOUD_TLS_SERVER_NAME"] = "wrong.test"
        with self.assertRaises(aiohttp.ClientConnectorCertificateError):
            asyncio.run(identity.request_json("GET", self.base + "/rejected"))
        self.assertEqual(self.requests, ["/login-test", "/objects-test"])

    def test_private_override_is_limited_to_the_configured_nextcloud_path(self):
        os.environ["NEXTCLOUD_PERSONAL_PRIVATE_TLS"] = "1"
        os.environ["NEXTCLOUD_BASE_URL"] = os.environ["NEXTCLOUD_PUBLIC_URL"] = self.base + "/nextcloud"
        with self.assertRaises(aiohttp.ClientConnectorCertificateError):
            asyncio.run(identity.request_json("GET", self.base + "/outside"))
        self.assertEqual(self.requests, [])

    def test_redirect_is_not_followed_and_bad_states_fail(self):
        type(self).reply_status = 302
        with self.assertRaises(RuntimeError):
            healthcheck._check_nextcloud()
        self.assertEqual(self.requests, ["/status.php"])
        type(self).reply_status = 200
        for body in (b'{"installed":false}', b'{"installed":true,"maintenance":true}', b'[]', b' ' * 65537):
            with self.subTest(body_length=len(body)):
                type(self).reply_body = body
                with self.assertRaises(RuntimeError):
                    healthcheck._check_nextcloud()
