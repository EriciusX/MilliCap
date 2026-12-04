#!/bin/sh
# Builds interceptions/bin/millicap_input.dll (x64 Windows, no Python dependency) with MinGW-w64.
#   Linux/WSL: sudo apt install gcc-mingw-w64-x86-64 && sh native/build.sh
#   Windows (MSYS2 MinGW64 shell): CC=gcc sh native/build.sh
set -e
cd "$(dirname "$0")/.."
CC=${CC:-x86_64-w64-mingw32-gcc}
mkdir -p interceptions/bin
$CC -std=c11 -O2 -Wall -Wextra -s -shared -static-libgcc -o interceptions/bin/millicap_input.dll native/millicap_input.c
echo "built interceptions/bin/millicap_input.dll"
