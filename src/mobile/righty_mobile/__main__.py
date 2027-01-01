"""Allow running with `python -m righty_mobile`."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
