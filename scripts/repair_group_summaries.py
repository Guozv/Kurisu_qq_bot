"""Clean confirmed legacy group summary leaves in a consistent SQLite snapshot."""
import argparse
import json
import pathlib
import sqlite3
from urllib.parse import quote

from packages.core.group_summary_repair import migrate

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("database")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    path = pathlib.Path(args.database).resolve(strict=True)
    if not args.apply and any(pathlib.Path(str(path) + s).exists() for s in ("-journal", "-wal")):
        parser.error("dry run requires a standalone consistent snapshot")
    mode = "mode=rw" if args.apply else "mode=ro&immutable=1"
    con = sqlite3.connect("file:" + quote(str(path)) + "?" + mode, uri=True)
    try:
        print(json.dumps(migrate(con, args.apply), sort_keys=True))
    finally:
        con.close()
