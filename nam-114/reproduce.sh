#!/usr/bin/env bash
# Run from the extracted bundle. Pass a clean upstream checkout with full history.
set -euo pipefail
repo=$(realpath "$1")
base=6b8506d48679b84465eb9455ce2a7bbe272fb6eb
old=13793f78c52075ce59b6d693ec97837562b37592
test "$(git -C "$repo" rev-parse HEAD)" = "$base"
test ! -e firmware
ln -s "$repo/firmware" firmware
trap 'unlink firmware' EXIT
git -C "$repo" show "$old:firmware/dsp/nam_a2.cpp" > before.cpp
cp firmware/dsp/nam_a2.cpp main.cpp
patch -s -F0 -o candidate.cpp main.cpp < nam-114.patch
sha256sum -c sources.sha256
sed 's/gnu::optimize("Os")/gnu::optimize("O3")/' main.cpp > flags.cpp
model=$(bash "$repo/tests/test_nam.sh")
python3 "$repo/tools/nam2os.py" "$model" -o A2
bash build.sh main before flags candidate
python3 bench.py main before flags candidate
python3 verify.py
