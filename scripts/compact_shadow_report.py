#!/usr/bin/env python3
"""Read aggregate agentic compact shadow observations offline."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.compact_shadow_store import DEFAULT_HOURS, report  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=float, default=DEFAULT_HOURS, help="Lookback in hours (default: 72)")
    args = parser.parse_args(argv)
    try:
        result = report(hours=args.hours)
    except (OSError, ValueError):
        print("compact shadow report: invalid window or unavailable private store", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
