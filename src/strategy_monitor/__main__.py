"""Module execution entrypoint for `python -m strategy_monitor`."""

from __future__ import annotations

from strategy_monitor.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
