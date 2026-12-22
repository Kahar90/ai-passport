"""Stand-in for the `hermes` command. state/bin/hermes.cmd runs this file.

It answers the only two commands Passport runs, `gateway attach --json` and
`config set mcp_servers.passport.url URL`, from files in the run's state folder.
The WebSocket gateway itself runs inside tray_host.py.
"""
import json
import os
import sys
import time
from pathlib import Path


def main(state, argv):
    home = Path(state) / "hermes-stub"
    if "attach" in argv:
        ready = home / "ready.json"
        if (home / "starting").exists():  # Hermes needs this many seconds to start
            time.sleep(float((home / "starting").read_text("utf-8")))
            (home / "starting").unlink(missing_ok=True)
        if (home / "offline").exists() or not ready.exists():
            return 1
        record = json.loads(ready.read_text("utf-8"))
        # Passport only accepts the default profile of this LOCALAPPDATA.
        record["endpoint"]["profile_id"] = os.path.join(os.environ["LOCALAPPDATA"], "hermes")
        print(json.dumps(record))
        return 0
    if "config" in argv and "set" in argv:
        key, value = argv[-2:]
        (home / "config.json").write_text(json.dumps({key: value}), "utf-8")
        return 0
    print("hermes stub: unknown command", argv, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
