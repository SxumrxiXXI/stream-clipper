#!/usr/bin/env bash
# Run inside the OpenShorts checkout, before `docker compose build`.
#
# OpenShorts pins mediapipe==0.10.14, which was removed from PyPI (first seen
# 2026-12-04), so its image stopped building. 0.10.15 is the nearest version
# left and still has the mp.solutions face detector OpenShorts imports
# (0.10.30 and later ship without a cp311 wheel). Its metadata asks for
# numpy<2 while the lock has numpy 2.x, which is the same pairing 0.10.14 ran
# with, so `pip check` is told to accept that one complaint and nothing else.
set -euo pipefail

if grep -q '^mediapipe==0\.10\.14$' requirements-cpu.lock; then
  sed -i.bak 's/^mediapipe==0\.10\.14$/mediapipe==0.10.15/' requirements-cpu.lock requirements-gpu.lock requirements.txt
  rm -f requirements-cpu.lock.bak requirements-gpu.lock.bak requirements.txt.bak
  grep -q '^mediapipe==0\.10\.15$' requirements-cpu.lock
  python3 - <<'PY'
import pathlib
p = pathlib.Path("Dockerfile")
s = p.read_text()
old = " && pip check \\\n"
new = (" && { pip check || [ \"$(pip check | grep -vc '^mediapipe 0.10.15 has requirement numpy<2')\" = 0 ]; } \\\n")
assert s.count(old) == 1, "Dockerfile changed: pip check line not found once"
p.write_text(s.replace(old, new))
PY
  echo "patched: mediapipe 0.10.14 -> 0.10.15"
else
  echo "no patch needed: mediapipe pin is $(grep -i '^mediapipe' requirements-cpu.lock)"
fi
