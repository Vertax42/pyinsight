#!/usr/bin/env bash
# Fail the build if a library requires a glibc symbol version newer than the
# agreed baseline.
#
# glibc is backward but not forward compatible: a .so built against glibc 2.38
# will not load on a host running 2.35, and the failure surfaces as a bare
# "version `GLIBC_2.38' not found" at dlopen time -- long after the binary has
# been committed and shipped. Holding the baseline at 2.34 means one artifact
# runs on Ubuntu 22.04, 24.04 and later.
#
# The usual way to breach it is not an exotic API but plain sscanf/strtol/atoi:
# glibc >= 2.38 redirects those to __isoc23_* aliases, so merely compiling
# unchanged source on a newer distro raises the requirement. That is the
# regression this guard exists to catch.
#
# Usage: check_abi_baseline.sh <library> <max-glibc-version>
set -euo pipefail

lib=${1:?usage: check_abi_baseline.sh <library> <max-glibc-version>}
max=${2:?usage: check_abi_baseline.sh <library> <max-glibc-version>}

if ! command -v objdump >/dev/null 2>&1; then
    echo "check_abi_baseline: objdump not found, skipping ABI baseline check" >&2
    exit 0
fi

# True when $1 is strictly newer than $2 under version ordering.
newer_than() {
    [ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -1)" != "$2" ]
}

versions=$(objdump -T "$lib" | grep -o 'GLIBC_[0-9][0-9.]*' | sed 's/^GLIBC_//' | sort -uV)

bad=()
for v in $versions; do
    if newer_than "$v" "$max"; then bad+=("$v"); fi
done

if [ ${#bad[@]} -eq 0 ]; then
    highest=$(printf '%s\n' $versions | tail -1)
    echo "ABI baseline OK: $(basename "$lib") requires at most GLIBC_${highest:-none} (limit $max)"
    exit 0
fi

echo "" >&2
echo "ABI baseline VIOLATED: $(basename "$lib") requires glibc newer than $max" >&2
echo "It would fail to load on any host below GLIBC_${bad[0]}." >&2
echo "" >&2
for v in "${bad[@]}"; do
    objdump -T "$lib" | grep -F "(GLIBC_$v)" | while read -r line; do
        echo "    GLIBC_$v  ${line##* }" >&2
    done
done
echo "" >&2
echo "If these are __isoc23_* symbols, the source is calling sscanf/strtol/atoi;" >&2
echo "replace them with hand-rolled parsing (see parse_hex_u32 in" >&2
echo "Insight_9_receive.cpp). Otherwise build on the oldest supported distro," >&2
echo "or raise INSIGHT9_GLIBC_BASELINE if that host is genuinely dropped." >&2
exit 1
