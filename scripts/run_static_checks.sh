#!/usr/bin/env bash
set -euo pipefail
ruff check app tests scripts
ruff format --check app tests scripts
bandit -r app -ll -ii
radon cc app -a
radon mi app
