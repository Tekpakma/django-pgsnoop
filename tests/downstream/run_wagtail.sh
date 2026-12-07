#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
revision=9b4e6ce51bfbd678862cf1d0c54bdfeddbb4500c
workspace="$(mktemp -d)"
trap 'rm -rf -- "$workspace"' EXIT
report_path="${PGSNOOP_WAGTAIL_BENCHMARK_REPORT:-}"
if [[ -n "$report_path" && "$report_path" != /* ]]; then
    report_path="$PWD/$report_path"
fi

if (( $# > 1 )); then
    printf 'Usage: bash %s [path-to-pgsnoop-wheel]\n' "$0" >&2
    exit 2
fi

export UV_CACHE_DIR="${UV_CACHE_DIR:-$workspace/cache}"
export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-$workspace/python}"
if (( $# == 0 )); then
    uv build --wheel --out-dir "$workspace/dist" "$repo_root"
    wheels=("$workspace"/dist/django_pgsnoop-*.whl)
    wheel="${wheels[0]}"
else
    wheel="$(cd -- "$(dirname -- "$1")" && pwd)/$(basename -- "$1")"
fi

uv venv --python 3.14 "$workspace/venv"
python="$workspace/venv/bin/python"
mkdir "$workspace/site"
"$python" -c 'from sys import argv; from urllib.request import urlretrieve; urlretrieve(*argv[1:])' \
    "https://codeload.github.com/wagtail/wagtail.org/tar.gz/$revision" "$workspace/site.tar.gz"
tar -xzf "$workspace/site.tar.gz" -C "$workspace/site" --strip-components=1
uv pip install --python "$python" "$workspace/site" "$wheel" 'psycopg[binary]'

# Run away from the pgsnoop checkout so imports resolve to the installed wheel.
cd "$workspace/site"
export PYTHONPATH="$repo_root/tests/downstream"
export DJANGO_SETTINGS_MODULE=wagtail_site.settings
"$python" -m django pgsnoop_makemigrations wagtailcore
"$python" -m django pgsnoop_makemigrations --check
"$python" -m django test wagtail_site.contract --noinput

if [[ -n "${PGSNOOP_WAGTAIL_BENCHMARK_ROWS:-}" ]]; then
    benchmark_args=(--rows "$PGSNOOP_WAGTAIL_BENCHMARK_ROWS")
    if [[ -n "$report_path" ]]; then
        benchmark_args+=(--output "$report_path")
    fi
    if [[ "${PGSNOOP_WAGTAIL_DATABASE_WORK:-0}" == "1" ]]; then
        benchmark_args+=(--database-work)
    fi
    if [[ "${PGSNOOP_WAGTAIL_ENFORCE_OBJECTIVES:-0}" == "1" ]]; then
        benchmark_args+=(--enforce-objectives)
    fi
    PYTHONPATH="$PYTHONPATH:$repo_root/tests" \
        "$python" -m django pgsnoop_benchmark_wagtail "${benchmark_args[@]}"
fi
