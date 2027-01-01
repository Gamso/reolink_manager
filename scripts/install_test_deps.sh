#!/bin/bash
# Install the test dependencies with the versions Home Assistant pins.
#
# pytest-homeassistant-custom-component pins homeassistant itself, but pip then
# picks the newest release of everything Home Assistant only pins in its own
# package_constraints.txt (habluetooth...). Those can be incompatible with the
# test fixtures, so install once to learn the Home Assistant version, then again
# under that version's constraints.

set -e

cd "$(dirname "$0")/.."

pip install -r requirements_test.txt
constraints=$(python -c "import importlib.util, pathlib; print(pathlib.Path(importlib.util.find_spec('homeassistant').origin).parent / 'package_constraints.txt')")
pip install -r requirements_test.txt -c "${constraints}"
