"""Verified Nextcloud TLS, including a private CA and certificate DNS name."""
import os
import ssl


def tls_options() -> dict:
    ca = os.getenv("NEXTCLOUD_CA_FILE", "").strip()
    options = {"ssl": ssl.create_default_context(cafile=ca) if ca else True}
    hostname = os.getenv("NEXTCLOUD_TLS_SERVER_NAME", "").strip()
    if hostname:
        options["server_hostname"] = hostname
    return options
