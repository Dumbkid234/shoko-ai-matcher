#!/usr/bin/env python3
import os
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from matcher.web import start_server

if __name__ == "__main__":
    start_server()
