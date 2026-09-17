import json
import sys
from pathlib import Path

from paperbull.api.app import create_app
from paperbull.config import Settings


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit("usage: python scripts/export_openapi.py <output.json>")
    app = create_app(Settings(env="test"))
    Path(sys.argv[1]).write_text(json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
