#!/usr/bin/env bash
set -euo pipefail

image=${1:?expected a tagged image}
for attempt in 1 2 3; do
    echo "Pushing ${image} (attempt ${attempt}/3)"
    if timeout --kill-after=5s 10m docker push "${image}"; then
        exit 0
    else
        status=$?
    fi
    echo "Push failed (exit ${status})" >&2
    if [[ ${attempt} == 3 ]]; then
        exit "${status}"
    fi
    sleep 15
done
