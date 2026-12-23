#!/usr/bin/env python3
"""Satsfy: a local-first stem catalog and Lightning buyer API.

Run it with `python3 satsfy.py`. The work lives in catalog.py, lightning.py,
server.py, and cli.py. This module re-exports those names so existing imports
keep working.
"""
from catalog import *  # noqa: F401,F403
from lightning import *  # noqa: F401,F403
from server import *  # noqa: F401,F403
from cli import *  # noqa: F401,F403
from catalog import _BEARER_RE, _GENERATOR_PATTERNS, _MAKERS
from lightning import _LIGHTNING_CACHE
from server import _NOSTR_CACHE

if __name__ == "__main__":
    raise SystemExit(main())
