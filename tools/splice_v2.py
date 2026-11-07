#!/usr/bin/env python3
"""Compatibility entry point: board/tasks.csv is the only card source.

No hard-coded cards or /tmp/board.txt are used. See board/README.md.
"""
import sys
from render_board_csv import main

if __name__ == '__main__':
    sys.exit(main(['--write', *sys.argv[1:]]))
