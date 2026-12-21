"""Startup recovery ownership, separate from loop restarts."""


def recover_startup(role, *, identity_recover, material_recover, protocol_recover):
    if role not in {'legacy','core','telegram','summary','automatic'}:
        raise ValueError('Unknown startup role')
    if role in {'legacy','telegram'}:
        identity_recover()
    if role in {'legacy','core'}:
        # Reconcile durable summary receipts before generic material recovery.
        protocol_recover()
        material_recover()
