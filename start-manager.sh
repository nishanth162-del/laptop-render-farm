#!/bin/sh
# Starts the manager on macOS or Linux.
cd "$(dirname "$0")" && exec python3 run.py manager "$@"
