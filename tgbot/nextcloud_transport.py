"""Verified Nextcloud TLS, including a private CA and certificate DNS name."""
import identity


def tls_options() -> dict:
    return identity.tls_options()
