#!/bin/bash
set -euo pipefail
root="$(cd -- "$(dirname -- "$0")" && pwd -P)"
jdk="${ALBUM_JDK:-/opt/homebrew/opt/openjdk}"
classes="$root/build/tests"
mkdir -p "$classes"
"$jdk/bin/javac" -encoding UTF-8 -d "$classes" "$root"/src/local/spark/album/{Photo,AlbumServer,EventLog}.java "$root/test/AlbumTest.java"
"$jdk/bin/java" -ea -cp "$classes" local.spark.album.AlbumTest
