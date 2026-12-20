#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../../../.." && pwd)"
OUT_FILE="${1:-$REPO_ROOT/Master/gateway/dashboard/static/face-preview.wasm}"
EMSDK_IMAGE="${AINEKIO_EMSDK_IMAGE:-emscripten/emsdk:3.1.73}"

mkdir -p "$(dirname -- "$OUT_FILE")"

EMCC_ARGS=(
  -O3
  -flto
  -Wall
  -Wextra
  -Werror
  -I Slave/software/faces/include
  -I Slave/software/faces
  Slave/software/faces/tools/face_preview_wasm.c
  Slave/software/faces/face.c
  Slave/software/faces/face_cyclops.c
  Slave/software/faces/face_retro_oled.c
  Slave/software/faces/face_mecha_slit.c
  Slave/software/faces/face_aperture.c
  --no-entry
  -sSTANDALONE_WASM=1
  -sALLOW_MEMORY_GROWTH=0
  -sINITIAL_MEMORY=1048576
  "-sEXPORTED_FUNCTIONS=['_face_preview_width','_face_preview_height','_face_preview_count','_face_preview_style_count','_face_preview_rgba_ptr','_face_preview_name_ptr','_face_preview_period_ms','_face_preview_style_key_ptr','_face_preview_style_label_ptr','_face_preview_render']"
)

if command -v emcc >/dev/null 2>&1; then
  (cd "$REPO_ROOT" && emcc "${EMCC_ARGS[@]}" -o "$OUT_FILE")
else
  REL_OUT="$(python3 -c 'import os,sys; print(os.path.relpath(sys.argv[1], sys.argv[2]))' "$OUT_FILE" "$REPO_ROOT")"
  docker run --rm \
    -u "$(id -u):$(id -g)" \
    -v "$REPO_ROOT:/work" \
    -w /work \
    "$EMSDK_IMAGE" \
    emcc "${EMCC_ARGS[@]}" -o "$REL_OUT"
fi

ls -lh "$OUT_FILE"
