#!/bin/sh
# Install the already-built Loopcut (build-full-glogfix) to /usr.
# Builds nothing: run `ninja -C build-full-glogfix` as your user first, so root never
# writes into the build folder.
set -eu
cd "$(dirname "$0")"
BUILD=build-full-glogfix

[ -x "$BUILD/bin/blender" ] || { echo "no $BUILD/bin/blender: build first" >&2; exit 1; }

sudo cmake --install "$BUILD"

/usr/bin/blender -b --factory-startup --python-expr \
  "import addon_utils; print('installed loopcut', [m.bl_info['version'] for m in addon_utils.modules() if m.__name__.endswith('loopcut')])" \
  2>&1 | grep -E '^Blender|installed loopcut'
