"""Run the bot from a source checkout without setting PYTHONPATH."""

import sys
from pathlib import Path

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parent / 'src'))
    from pguard_tg.app.cli import main

    sys.exit(main())
