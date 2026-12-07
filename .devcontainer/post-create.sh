#!/usr/bin/env bash
# Runs once, when the Codespace (or dev container) is created: install labmux and put the
# demonstration's lab in place.
#
# The bench is examples/demo/lab.yaml: simulated instruments only, simulation sped up 100 times, no
# standing approval (every pipetting plan waits for you), instructions for the model. It is copied to
# demo/lab.yaml (ignored by git) so that the lab's state (demo/.labmux/) and the saved automations
# (demo/automations/) live there and never end up in a commit. An existing demo/lab.yaml is kept.
set -euo pipefail
cd "$(dirname "$0")/.."

python -m pip install --upgrade pip
python -m pip install -e '.[all]'

mkdir -p demo
if [ ! -f demo/lab.yaml ]; then
  cp examples/demo/lab.yaml demo/lab.yaml
  echo "The demonstration lab is in demo/lab.yaml (everything on it is simulated)."
else
  echo "Keeping the existing demo/lab.yaml."
fi
labmux check -c demo/lab.yaml || echo "warning: 'labmux check -c demo/lab.yaml' reported problems (see above)."
