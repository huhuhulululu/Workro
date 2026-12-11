#!/bin/sh
set -eu

tarball=""
suite_cmd=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --tarball)
            if [ "$#" -lt 2 ]; then
                printf 'missing value for --tarball\n' >&2
                exit 64
            fi
            tarball="$2"
            shift 2
            ;;
        --suite-cmd)
            if [ "$#" -lt 2 ]; then
                printf 'missing value for --suite-cmd\n' >&2
                exit 64
            fi
            suite_cmd="$2"
            shift 2
            ;;
        *)
            printf 'unexpected argument: %s\n' "$1" >&2
            exit 64
            ;;
    esac
done

if [ -z "$tarball" ] || [ ! -f "$tarball" ] || [ -z "$suite_cmd" ]; then
    printf 'usage: fake_entry.sh --tarball <path> --suite-cmd <cmd>\n' >&2
    exit 64
fi

tmp_base="${TMPDIR:-/tmp}"
tmp_base="${tmp_base%/}"
workdir="$(mktemp -d "${tmp_base}/fake-rsuite.XXXXXX")"
cleanup() {
    rm -rf "$workdir"
}
trap cleanup EXIT

tar -xf "$tarball" -C "$workdir"
rc=0
(cd "$workdir" && /bin/sh -c "$suite_cmd") || rc=$?
exit "$rc"
