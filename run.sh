#!/bin/bash
# Launch PH Player (local web player)
cd "$(dirname "$0")"
exec python3 server.py --open "$@"
