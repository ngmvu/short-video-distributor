"""Check Google Flow's current UI with a saved profile (read only, no credits used).

    python scripts/probe_flow_ui.py --profile g [--show]

Writes storage/flow_debug/probe-<profile>-<time>.png / -settings.png / -tile-menu.png / .json and
prints which FLOW_*_SELECTOR still match. Close the bot's Chrome for that profile first (a Chrome
profile can only be open once).
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.flow_probe import probe, summary  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--profile", default="default", help="Flow profile (a, b, … or default)")
    parser.add_argument("--show", action="store_true", help="open a visible Chrome window instead of headless")
    parser.add_argument("--wait", type=float, default=8.0, help="seconds to let the project load")
    args = parser.parse_args()
    report = asyncio.run(probe(args.profile, headless=not args.show, wait_seconds=args.wait))
    print(summary(report))
    print("\nẢnh:", *report["screenshots"], sep="\n  ")
    print("Báo cáo đầy đủ:", report["report_file"])


if __name__ == "__main__":
    main()
