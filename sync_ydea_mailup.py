#!/usr/bin/env python3
"""Sync Ydea Cloud into MailUp: read_ydea.py, then write_mailup.py.

The command to run on a schedule and on request. It reads Ydea into
ydea-clienti.json next to the script, then imports it into MailUp. If the
read fails, MailUp is not touched. No CSV and no check lists: for those, run
read_ydea.py --format both --check-lists by hand.

Dry run by default, like write_mailup.py: add --apply to write to MailUp.
--create-groups, --max-removals and --import-timeout are passed to
write_mailup.py. Options are checked before the long read of Ydea starts.
"""

import argparse
import os
import subprocess
import sys

BANNER = r"""
 /$$     /$$    /$$                           /$$          /$$      /$$           /$$ /$$
|  $$   /$$/   | $$                          |  $$        | $$$    /$$$          |__/| $$
 \  $$ /$$//$$$$$$$  /$$$$$$   /$$$$$$        \  $$       | $$$$  /$$$$  /$$$$$$  /$$| $$ /$$   /$$  /$$$$$$
  \  $$$$//$$__  $$ /$$__  $$ |____  $$        \  $$      | $$ $$/$$ $$ |____  $$| $$| $$| $$  | $$ /$$__  $$
   \  $$/| $$  | $$| $$$$$$$$  /$$$$$$$         /$$/      | $$  $$$| $$  /$$$$$$$| $$| $$| $$  | $$| $$  \ $$
    | $$ | $$  | $$| $$_____/ /$$__  $$        /$$/       | $$\  $ | $$ /$$__  $$| $$| $$| $$  | $$| $$  | $$
    | $$ |  $$$$$$$|  $$$$$$$|  $$$$$$$       /$$/        | $$ \/  | $$|  $$$$$$$| $$| $$|  $$$$$$/| $$$$$$$/
    |__/  \_______/ \_______/ \_______/      |__/         |__/     |__/ \_______/|__/|__/ \______/ | $$____/
                                                                                                   | $$
                                                                                                   | $$
                                                                                                   |__/
"""


def main():
    script_dir = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(
        description="Read Ydea and sync it into MailUp.")
    parser.add_argument("--apply", action="store_true",
                        help="write to MailUp; without it write_mailup.py only reports what it would do")
    parser.add_argument("--env-file", default=os.path.join(script_dir, ".env"),
                        help="env file for both steps (default: .env next to the script)")
    parser.add_argument("--create-groups", action="store_true",
                        help="create the MailUp groups if missing (first run on a list)")
    parser.add_argument("--max-removals", type=float, metavar="PERCENT",
                        help="passed to write_mailup.py (default there: 10)")
    parser.add_argument("--import-timeout", type=float, metavar="MINUTES",
                        help="passed to write_mailup.py (default there: 30)")
    args = parser.parse_args()
    write_options = (["--apply"] if args.apply else []) + (["--create-groups"] if args.create_groups else [])
    for option, value in (("--max-removals", args.max_removals), ("--import-timeout", args.import_timeout)):
        if value is not None:
            write_options += [option, f"{value:g}"]

    print(BANNER, flush=True)
    output = os.path.join(script_dir, "ydea-clienti")
    steps = [
        ["read_ydea.py", "--format", "json", "--output", output, "--env-file", args.env_file],
        ["write_mailup.py", "--input", output + ".json", "--env-file", args.env_file] + write_options,
    ]
    for script, *options in steps:
        print(f"== {script}", file=sys.stderr, flush=True)
        result = subprocess.run([sys.executable, os.path.join(script_dir, script), *options])
        if result.returncode != 0:
            print(f"{script} failed (exit {result.returncode}): stopped", file=sys.stderr)
            return result.returncode
    return 0


if __name__ == "__main__":
    sys.exit(main())
