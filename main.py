#!/usr/bin/env python3
"""Sandbox entrypoint for predicted-perps-week-01.

The live bot runs outside the sandbox on our own infrastructure;
the only scored sandbox artifact is PREDICTED.json, the
bind-by-receipt file linking this entry to the fresh predicted.gg
agent. This entrypoint copies it byte for byte from the bot
directory to the output directory, so two runs produce identical
output. It reads no secrets and uses no network.
"""

import os
import shutil
import sys

NAME = "PREDICTED.json"


def run(environ=None):
    env = environ or os.environ
    source_dir = env.get("MAKEFUN_BOT_DIR") or "/bot"
    output_dir = env.get("MAKEFUN_OUTPUT_DIR") or "/output"
    incoming = os.path.join(source_dir, NAME)
    if not os.path.isfile(incoming) or os.path.getsize(incoming) == 0:
        print(f"missing or empty {incoming}", file=sys.stderr)
        return 1
    os.makedirs(output_dir, exist_ok=True)
    shutil.copyfile(incoming, os.path.join(output_dir, NAME))
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
