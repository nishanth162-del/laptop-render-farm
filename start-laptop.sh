#!/bin/sh
# Starts the laptop app on macOS or Linux.
cd "$(dirname "$0")" && exec python3 run.py laptop "$@"
