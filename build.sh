#!/bin/sh
set -eu
base=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
dest=${1:?supply a package staging directory}
sdk=${DOTNET:-dotnet}
make -C "$base/native"
"$sdk" build "$base/plugin/Jellyfin.Plugin.MetalFin.csproj" -c Release --nologo -p:NuGetAudit=false
mkdir -p "$dest/worker" "$dest/native"
install -m 644 "$base/plugin/bin/Release/net10.0/Jellyfin.Plugin.MetalFin.dll" "$base/meta.json" "$dest/"
install -m 644 "$base/worker/segment.py" "$dest/worker/"
install -m 755 "$base/native/jellyfin-metalfin-vt" "$dest/native/"
