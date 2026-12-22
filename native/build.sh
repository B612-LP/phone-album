#!/bin/bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
mkdir -p build
cc=(xcrun --sdk macosx clang -O2 -fobjc-arc -Wall -Wextra
    -framework Foundation -framework AppKit -framework CoreGraphics
    -framework ImageIO -framework CoreServices -framework Accelerate -lz)
"${cc[@]}" album-helper.m -o build/album-helper
if [[ ${1:-} == test ]]; then
    "${cc[@]}" test.m -o build/test-helper
    build/test-helper
fi
