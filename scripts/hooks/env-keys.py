#!/usr/bin/env python3
"""Edit a `.env` file's keys without any of its values entering an agent's transcript.

The Edit tool needs a prior Read, and a Read of a `.env` puts every secret in it into
the session's context, where it stays for every later turn and in the transcript the
fix pass reads. The shell alternative -- a regex in PowerShell or `sed` -- is the patch
script `engineering.md` bans. This is the third way: every verb prints key names and
status lines only, and `set` takes its value from stdin or a named environment
variable, never from argv, which a transcript records.

    python scripts/hooks/env-keys.py list                    # key names only
    python scripts/hooks/env-keys.py unset KEY [KEY ...]     # remove every line for each
    python scripts/hooks/env-keys.py set KEY < value-file    # value from stdin
    python scripts/hooks/env-keys.py set KEY --from-env VAR  # value from $VAR

`--file` names a file other than `./.env`. Comments, blank lines, other keys and the
file's line endings are kept as they were.

Stdlib only, as every file in `scripts/hooks/` is. Tested in
`scripts/hooks/tests/test_env_keys.py`.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
VALID_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def key_of(line: str) -> str | None:
    """The key a `.env` line assigns, or None for a comment, a blank or anything else."""
    match = KEY_RE.match(line)
    return match.group(1) if match else None


def keys(text: str) -> list[str]:
    """Every key `text` assigns, in file order, each once."""
    seen: list[str] = []
    for line in text.splitlines():
        key = key_of(line)
        if key and key not in seen:
            seen.append(key)
    return seen


def newline_of(text: str) -> str:
    """The line ending `text` already uses: CRLF if any line has one, else LF."""
    return "\r\n" if "\r\n" in text else "\n"


def unset_keys(text: str, names: list[str]) -> tuple[str, list[str]]:
    """`text` with every line assigning one of `names` removed, and the names it held."""
    lines = text.splitlines(keepends=True)
    kept = [line for line in lines if key_of(line) not in names]
    removed = [name for name in names if any(key_of(line) == name for line in lines)]
    return "".join(kept), removed


def quoted(value: str) -> str:
    """`value` as a `.env` right-hand side: bare when it is safe to be, else double-quoted."""
    if value and re.fullmatch(r"[A-Za-z0-9_./:@+,-]*", value):
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def set_key(text: str, name: str, value: str) -> tuple[str, bool]:
    """`text` with `name` assigned `value`, and whether it replaced an existing line.

    The first line assigning `name` is rewritten in place, keeping an `export ` prefix;
    any later duplicate is dropped, since dotenv loaders disagree on which one wins.
    With none, the line is appended.
    """
    if not VALID_KEY.match(name):
        raise ValueError(f"not a .env key name: {name!r}")
    if "\n" in value or "\r" in value:
        raise ValueError(f"the value for {name} spans lines; a .env line cannot hold it")
    newline = newline_of(text)
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    replaced = False
    for line in lines:
        if key_of(line) != name:
            out.append(line)
            continue
        if replaced:
            continue
        prefix = "export " if line.lstrip().startswith("export") else ""
        ending = line[len(line.rstrip("\r\n")) :] or newline
        out.append(f"{prefix}{name}={quoted(value)}{ending}")
        replaced = True
    if not replaced:
        if out and not out[-1].endswith(("\n", "\r")):
            out[-1] += newline
        out.append(f"{name}={quoted(value)}{newline}")
    return "".join(out), replaced


def read_text(path: Path) -> str:
    """The file's text with its line endings intact; empty when it does not exist."""
    if not path.exists():
        return ""
    with path.open(encoding="utf-8", newline="") as handle:
        return handle.read()


def write_text(path: Path, text: str) -> None:
    """Write `text` with its line endings exactly as they are."""
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)


def stdin_value(stream) -> str:
    """The value piped on stdin: its first line, without the line ending."""
    data = stream.read()
    return data.splitlines()[0] if data else ""


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--file", default=".env", help="the .env file (default ./.env)")
    verbs = parser.add_subparsers(dest="verb", required=True)
    verbs.add_parser("list", help="print the key names, never a value")
    unset = verbs.add_parser("unset", help="remove every line assigning each key")
    unset.add_argument("names", nargs="+")
    put = verbs.add_parser("set", help="assign a key; the value comes from stdin or --from-env")
    put.add_argument("name")
    put.add_argument("--from-env", metavar="VAR", help="read the value from this variable")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None, stdin=None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    path = Path(args.file)
    text = read_text(path)
    if args.verb == "list":
        for key in keys(text):
            print(key)
        return 0
    if args.verb == "unset":
        updated, removed = unset_keys(text, args.names)
        if removed:
            write_text(path, updated)
        for name in args.names:
            print(f"{'removed' if name in removed else 'absent '} {name} in {path}")
        return 0
    if args.from_env:
        if args.from_env not in os.environ:
            print(f"error: ${args.from_env} is not set", file=sys.stderr)
            return 1
        value = os.environ[args.from_env]
    else:
        value = stdin_value(stdin if stdin is not None else sys.stdin)
    try:
        updated, replaced = set_key(text, args.name, value)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    write_text(path, updated)
    print(f"{'replaced' if replaced else 'added'} {args.name} in {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
