#!/bin/bash
cd "$(dirname "$0")"
exec >> "$PWD/stdout.log" 2>&1
echo "=== launched at $(date) ==="
echo "PATH=$PATH"
echo "HOME=$HOME"
exec ./venv/bin/python monitor.py
