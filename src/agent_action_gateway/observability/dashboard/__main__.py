"""`python -m agent_action_gateway.observability.dashboard --db data/runtime.db`"""

from __future__ import annotations

import argparse

from agent_action_gateway.observability.dashboard.server import serve


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/runtime.db")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    serve(args.db, args.host, args.port)


if __name__ == "__main__":
    main()
