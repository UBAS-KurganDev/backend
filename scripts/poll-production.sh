#!/usr/bin/env bash

set -Eeuo pipefail

readonly DEPLOY_ROOT="${UBAS_DEPLOY_ROOT:-/opt/ubas}"
readonly TRACKED_IMAGE="ghcr.io/ubas-kurgandev/backend:master"
readonly DOCKER_CONFIG_DIR="${UBAS_DOCKER_CONFIG:-${DEPLOY_ROOT}/.docker-ghcr}"

export DOCKER_CONFIG="${DOCKER_CONFIG_DIR}"

cd "${DEPLOY_ROOT}"
install -d -m 0700 "${DOCKER_CONFIG_DIR}"
if [[ ! -f "${DOCKER_CONFIG_DIR}/config.json" ]]; then
  printf '%s\n' '{}' >"${DOCKER_CONFIG_DIR}/config.json.next"
  chmod 0600 "${DOCKER_CONFIG_DIR}/config.json.next"
  mv -f \
    "${DOCKER_CONFIG_DIR}/config.json.next" \
    "${DOCKER_CONFIG_DIR}/config.json"
fi
exec 9>"${DEPLOY_ROOT}/poll.lock"
if ! flock --nonblock 9; then
  echo "Another registry poll is already running"
  exit 0
fi

container_id=""
release_dir=""
cleanup() {
  if [[ -n "${container_id}" ]]; then
    docker rm --force "${container_id}" >/dev/null 2>&1 || true
  fi
  if [[ -n "${release_dir}" ]]; then
    rm -rf -- "${release_dir}"
  fi
}
trap cleanup EXIT

timeout --signal=TERM --kill-after=30s 600 \
  docker pull "${TRACKED_IMAGE}"
image_id="$(docker image inspect --format '{{.Id}}' "${TRACKED_IMAGE}")"
if [[ -f "${DEPLOY_ROOT}/.deployed-image-id" ]] \
  && [[ "$(<"${DEPLOY_ROOT}/.deployed-image-id")" == "${image_id}" ]]; then
  echo "Production image has not changed"
  exit 0
fi

release_id="$({
  docker image inspect \
    --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' \
    "${TRACKED_IMAGE}"
})"
if [[ ! "${release_id}" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Image has no valid revision label" >&2
  exit 1
fi
image_digest="$({
  docker image inspect \
    --format '{{range .RepoDigests}}{{println .}}{{end}}' \
    "${TRACKED_IMAGE}" \
    | grep --extended-regexp --max-count=1 \
      '^ghcr\.io/ubas-kurgandev/backend@sha256:[0-9a-f]{64}$'
})"
if [[ ! "${image_digest}" =~ ^ghcr\.io/ubas-kurgandev/backend@sha256:[0-9a-f]{64}$ ]]; then
  echo "Registry returned an unexpected image digest" >&2
  exit 1
fi

release_dir="${DEPLOY_ROOT}/staging/${release_id}"
rm -rf -- "${release_dir}"
install -d -m 0750 "${release_dir}"
container_id="$(docker create "${image_digest}")"
for file in compose.yaml deploy-production.sh planner.json poll-production.sh; do
  docker cp \
    "${container_id}:/opt/ubas-deployment/${file}" \
    "${release_dir}/${file}"
done
docker rm "${container_id}" >/dev/null
container_id=""

/bin/bash "${release_dir}/deploy-production.sh" \
  "${image_digest}" \
  "${release_id}"
printf '%s\n' "${image_id}" >"${DEPLOY_ROOT}/.deployed-image-id.next"
mv -f \
  "${DEPLOY_ROOT}/.deployed-image-id.next" \
  "${DEPLOY_ROOT}/.deployed-image-id"
