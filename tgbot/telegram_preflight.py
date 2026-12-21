"""Read-only Local Bot API readiness; no polling or outgoing chat messages."""
import json

import healthcheck


def main():
    try:
        healthcheck._check_telegram()
    except Exception as exc:
        # HTTPError/URLError text may contain the token-bearing request URL.
        print(json.dumps({'telegram_preflight': False, 'error_class': type(exc).__name__}))
        return 1
    print(json.dumps({'telegram_preflight': True, 'polling_started': False}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
