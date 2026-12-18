#!/bin/sh
set -eu

DATA_DIR="${CUEPORCH_DATA_DIR:-/data}"
COLLECTION_DIR="${DATA_DIR}/collection"
DB_PATH="${DATA_DIR}/institution.sqlite"
INSTITUTION="${CUEPORCH_INSTITUTION:-CuePorch}"

if [ -z "${CUEPORCH_OPERATOR_KEY:-}" ]; then
  echo "CUEPORCH_OPERATOR_KEY must be set" >&2
  exit 1
fi
if [ "${#CUEPORCH_OPERATOR_KEY}" -lt 24 ]; then
  echo "CUEPORCH_OPERATOR_KEY must contain at least 24 characters" >&2
  exit 1
fi

mkdir -p "${COLLECTION_DIR}/objects"

if [ ! -f "${COLLECTION_DIR}/manifest.json" ]; then
  python - "${COLLECTION_DIR}/manifest.json" "${INSTITUTION}" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
institution = sys.argv[2]
path.write_text(json.dumps({"institution": institution, "schema": 1, "works": []}), encoding="utf-8")
PY
fi

exec python /app/institution.py \
  --host "${CUEPORCH_BIND_HOST:-0.0.0.0}" \
  --port "${CUEPORCH_PORT:-19001}" \
  "${COLLECTION_DIR}" \
  "${DB_PATH}" \
  "${INSTITUTION}"
