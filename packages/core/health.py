import sys
import time

from packages.core.config import Settings
from packages.core.db import Database


def main():
    settings = Settings()
    name = sys.argv[1]
    threshold = float(sys.argv[2])
    state = Database(settings.database_path).get_state("health", name)
    healthy = state and time.time() - state["at"] < threshold and state["status"] != "error"
    print(f"{name}: {state.get('status') if state else 'not_started'}")
    raise SystemExit(0 if healthy else 1)


if __name__ == "__main__":
    main()
