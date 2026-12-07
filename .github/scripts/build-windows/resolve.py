#!/usr/bin/env python3
"""Check build-windows.yml's ref and version before the product checkout, in each job that checks it out.

The same rule as a Build DMG payload (build-dmg/payload.py): a full 40-character product commit
and an X.Y.Z version. Writes `ref` and `version` to GITHUB_OUTPUT and prints one line; a bad
input fails with the rule it broke.

Env: IN_REF, IN_VERSION, GITHUB_OUTPUT.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "build-dmg"))
from payload import PayloadError, parse_inputs  # noqa: E402


def main() -> int:
    try:
        payload = parse_inputs(os.environ["IN_REF"], os.environ["IN_VERSION"], "adhoc")["client_payload"]
    except PayloadError as error:
        print(f"payload: {error}")
        return 1
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        out.write(f"ref={payload['ref']}\n")
        out.write(f"version={payload['version']}\n")
    print(f"payload: ok {payload['version']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
