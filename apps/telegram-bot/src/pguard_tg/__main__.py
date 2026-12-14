import sys

from .config import ConfigError, load_config


def main() -> int:
    if sys.argv[1:] != ["check-config"]:
        print("ERROR invalid_command", file=sys.stderr)
        return 2
    try:
        load_config()
    except ConfigError as exc:
        print("ERROR", exc.code, file=sys.stderr)
        return 1
    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
