#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-crypto-week-02.

The make.fun grader runs this file twice in a network-isolated
container and expects byte-identical output: a verbatim copy of the
repository's PREDICTED.json (the bind-by-receipt file linking this
entry to the fresh predicted.gg agent) at /output/PREDICTED.json.

Paths are resolved defensively because the harness may mount the
repository at /bot, run from the repository root, or point
MAKEFUN_INPUT_DIR / MAKEFUN_OUTPUT_DIR at temporary directories.
No network, no secrets, no randomness: the copy is deterministic.
"""

import os
import sys


def candidate_sources():
    """Yield plausible locations of PREDICTED.json, best first."""
    here = os.path.dirname(os.path.abspath(__file__))
    seen = []
    for path in (
        os.path.join(here, "PREDICTED.json"),
        "/bot/PREDICTED.json",
        os.path.join(os.getcwd(), "PREDICTED.json"),
    ):
        if path not in seen:
            seen.append(path)
            yield path
    input_dir = os.environ.get("MAKEFUN_INPUT_DIR")
    if input_dir:
        yield os.path.join(input_dir, "PREDICTED.json")


def output_path():
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "/output")
    return os.path.join(out_dir, "PREDICTED.json")


def main():
    source = None
    for path in candidate_sources():
        if os.path.isfile(path):
            source = path
            break
    if source is None:
        print("PREDICTED.json not found", file=sys.stderr)
        return 1
    dest = output_path()
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(source, "rb") as fh:
        payload = fh.read()
    if not payload.strip():
        print("PREDICTED.json is empty", file=sys.stderr)
        return 1
    # Write via a temp file in the same directory, then rename, so a
    # killed run never leaves a torn output behind.
    tmp = dest + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(payload)
    os.replace(tmp, dest)
    print(f"copied {len(payload)} bytes from {source} to {dest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
