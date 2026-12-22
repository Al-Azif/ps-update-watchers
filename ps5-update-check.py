#!/usr/bin/env python3
"""Legacy launcher for the installable PS5 watcher.

Keep this path importable: callers may load it with ``runpy`` or patch its
module globals. The implementation now lives in ``ps_update_watchers``.
"""

from __future__ import annotations

import sys
from pathlib import Path

from ps_update_watchers import ps5_update_check as _impl
from ps_update_watchers._compat import bind_legacy_module

_SCRIPT_PATH = Path(__file__).resolve()
_impl.use_legacy_script_dir(_SCRIPT_PATH.parent)
bind_legacy_module(sys.modules[__name__], _impl)

if __name__ == "__main__":
    raise SystemExit(_impl.main())
