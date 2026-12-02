#!/usr/bin/env bash
set -euo pipefail

# --- configuration -----------------------------------------------------------

REPO_URL="${REPO_URL:-https://github.com/envoyproxy/envoy}"
BASE_IMAGE="${BASE_IMAGE:-ghcr.io/gardenlinux/gardenlinux/fips:1877.22}"
PROJECT_ROOT="${PROJECT_ROOT:-$(pwd)}"
WORKDIR="${WORKDIR:-${PROJECT_ROOT}/.build/envoy-fips-build}"
IMAGE_NAME="${IMAGE_NAME:-gl-fips-envoy}"
ARCH="${ARCH:-$(uname -m | sed 's/x86_64/amd64/;s/aarch64/arm64/')}"
VERSION="${VERSION:-1.40.1}"
UPSTREAM_GIT_SHA="${UPSTREAM_GIT_SHA:-86af01fdec40c31d025c495a4aa303c4126b2fd0}"
BUILD_IMAGE="${BUILD_IMAGE:-docker.io/envoyproxy/envoy-build@sha256:0ec8c3295229234f5a5663b858d9e217fd409e2eba22afe7a9c6e4f634bd7ea8}"

# --- prerequisites -----------------------------------------------------------

check_tool() { command -v "$1" &>/dev/null || { echo "error: $1 not found" >&2; exit 1; }; }
check_tool git
check_tool docker
docker buildx version &>/dev/null || { echo "error: docker buildx not available" >&2; exit 1; }

# --- buildx driver -----------------------------------------------------------

if ! docker buildx inspect fips-builder &>/dev/null; then
    docker buildx create --name fips-builder --driver docker-container
fi
docker buildx use fips-builder

# --- clone / checkout --------------------------------------------------------

CLONE_DIR="${PROJECT_ROOT}/.build/fips-port-envoy"
if [ ! -d "${CLONE_DIR}" ]; then
    git clone "${REPO_URL}" "${CLONE_DIR}"
fi
( cd "${CLONE_DIR}" && git checkout "v${VERSION}" && git checkout -- . )

# compat/openssl/prefixer/BUILD hardcodes amd64 libstdc++ sysroot include
# paths.  On arm64 those paths don't exist so <cassert> is not found.
# Fix by rewriting the two -isystem lines directly in the BUILD file before
# Bazel reads it, using the correct paths for the current architecture.
# We use direct file editing rather than a static patch + select() because
# select() on exec-platform constraints is not reliable for host-tool targets.
PREFIXER_BUILD="${CLONE_DIR}/compat/openssl/prefixer/BUILD"
HOST_ARCH="$(uname -m)"
if [ "${HOST_ARCH}" = "aarch64" ]; then
    sed -i \
        -e 's|sysroot_linux_amd64/usr/include/c++/13|sysroot_linux_arm64/usr/include/c++/13|g' \
        -e 's|sysroot_linux_amd64/usr/include/x86_64-linux-gnu/c++/13|sysroot_linux_arm64/usr/include/aarch64-linux-gnu/c++/13|g' \
        "${PREFIXER_BUILD}"
fi

# --- build envoy binary with Bazel + --config=openssl ------------------------

mkdir -p "${WORKDIR}"

# Write the inner build script to a file and bind-mount it into the container.
# A heredoc piped into `docker run` is unreliable: docker may consume stdin
# while pulling the image, so the script never reaches bash inside.
cat > "${WORKDIR}/bazel-build.sh" <<'ENDBUILD'
set -euo pipefail
git config --global --add safe.directory /source
sed -i 's/^build --jobs=HOST_CPUS-1/build --jobs=HOST_CPUS/' .bazelrc
bazel build \
    --config=openssl \
    -c opt \
    --remote_download_toplevel \
    //source/exe:envoy-static \
    @su-exec
ENDBUILD

# Initialise the Bazel cache volume with the correct ownership before the
# build user (envoybuild, uid from USER_UID) tries to write to it.
docker run --rm \
    --entrypoint /bin/bash \
    -v "envoy-bazel-cache-${ARCH}:/home/envoybuild/.cache/bazel" \
    "${BUILD_IMAGE}" \
    -c "mkdir -p /home/envoybuild/.cache/bazel && chown -R $(id -u):$(id -g) /home/envoybuild/.cache/bazel"

docker run --rm \
    --platform "linux/${ARCH}" \
    -e USER_UID="$(id -u)" \
    -v "${CLONE_DIR}:/source" \
    -v "${WORKDIR}:/build" \
    -v "envoy-bazel-cache-${ARCH}:/home/envoybuild/.cache/bazel" \
    -w /source \
    "${BUILD_IMAGE}" \
    bash /build/bazel-build.sh

# Copy artifacts out of the build container (bazel-bin is a symlink into the
# Docker volume which is not accessible on the host filesystem directly).
docker run --rm \
    -v "${CLONE_DIR}:/source" \
    -v "envoy-bazel-cache-${ARCH}:/home/envoybuild/.cache/bazel" \
    -v "${WORKDIR}:/out" \
    --entrypoint /bin/bash \
    "${BUILD_IMAGE}" \
    -c "
        cp /source/bazel-bin/source/exe/envoy-static /out/envoy
        SU_EXEC=\$(find /source/bazel-bin/external -name 'su-exec' -not -path '*.runfiles*' -type f | head -1)
        if [ -z \"\${SU_EXEC}\" ]; then echo 'error: su-exec not found' >&2; exit 1; fi
        cp \"\${SU_EXEC}\" /out/su-exec
        chmod 755 /out/envoy /out/su-exec
    "

cp "${CLONE_DIR}/distribution/docker/docker-entrypoint.sh" "${WORKDIR}/docker-entrypoint.sh"
cp "${CLONE_DIR}/configs/envoyproxy_io_proxy.yaml" "${WORKDIR}/envoy.yaml"

# --- generate Dockerfile.fips ------------------------------------------------

cat > "${WORKDIR}/Dockerfile.fips" <<DOCKERFILE
FROM ${BASE_IMAGE}
ARG UPSTREAM_GIT_SHA
LABEL org.opencontainers.image.description="A FIPS-enabled Envoy image"
LABEL org.opencontainers.image.licenses="Apache-2.0"
LABEL org.opencontainers.image.revision="\${UPSTREAM_GIT_SHA}"

RUN apt-get update -qq \
    && apt-get install -y --no-install-recommends ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

RUN groupadd --system envoy \\
    && useradd --system --gid envoy --no-create-home --shell /sbin/nologin envoy

RUN mkdir -p /etc/envoy
COPY envoy.yaml /etc/envoy/envoy.yaml
COPY envoy /usr/local/bin/envoy
COPY su-exec /usr/local/bin/su-exec
COPY docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod 755 /usr/local/bin/envoy /usr/local/bin/su-exec /docker-entrypoint.sh \
    && chown envoy:envoy /dev/stdout /dev/stderr || true

EXPOSE 10000
EXPOSE 9901
ENTRYPOINT ["/docker-entrypoint.sh"]
CMD ["envoy", "-c", "/etc/envoy/envoy.yaml"]
DOCKERFILE

# --- build -------------------------------------------------------------------

docker buildx build \
    --platform "linux/${ARCH}" \
    --build-arg UPSTREAM_GIT_SHA="${UPSTREAM_GIT_SHA}" \
    --load \
    --tag "${IMAGE_NAME}:${VERSION}-${ARCH}" \
    -f "${WORKDIR}/Dockerfile.fips" \
    "${WORKDIR}"

# --- report ------------------------------------------------------------------

echo "Built: ${IMAGE_NAME}:${VERSION}-${ARCH}"

# --- SBOM --------------------------------------------------------------------
# Syft version is pinned; update SYFT_VERSION to pick up a newer release.
SYFT_VERSION="${SYFT_VERSION:-1.57.1}"
SYFT_BIN="${WORKDIR}/syft"

install_syft() {
    local arch_syft
    arch_syft=$(uname -m | sed 's/x86_64/amd64/;s/aarch64/arm64/')
    local tarball="syft_${SYFT_VERSION}_linux_${arch_syft}.tar.gz"
    local checksum_file="syft_${SYFT_VERSION}_checksums.txt"
    local base_url="https://github.com/anchore/syft/releases/download/v${SYFT_VERSION}"

    curl -sSfL "${base_url}/${tarball}"       -o "/tmp/${tarball}"
    curl -sSfL "${base_url}/${checksum_file}" -o "/tmp/${checksum_file}"
    grep "${tarball}" "/tmp/${checksum_file}" | (cd /tmp && sha256sum -c)
    tar -xzf "/tmp/${tarball}" -C "${WORKDIR}" syft
    chmod +x "${SYFT_BIN}"
}

if command -v syft &>/dev/null && syft version 2>/dev/null | grep -q "${SYFT_VERSION}"; then
    cp "$(command -v syft)" "${SYFT_BIN}"
elif ! { [ -x "${SYFT_BIN}" ] && "${SYFT_BIN}" version 2>/dev/null | grep -q "${SYFT_VERSION}"; }; then
    install_syft
fi

# Phase 2: scan the final image for OS packages + language packages.
# Catalogers are driven by syft.yaml (catalogers.default).
IMAGE_NAME_BASE=$(basename "${IMAGE_NAME}")
SBOM_TMP="${WORKDIR}/${IMAGE_NAME_BASE}-${VERSION}-${ARCH}.raw.cdx.json"
SBOM_OUT="${WORKDIR}/${IMAGE_NAME_BASE}-${VERSION}-${ARCH}.cdx.json"

"${SYFT_BIN}" "${IMAGE_NAME}:${VERSION}-${ARCH}" \
    --output "cyclonedx-json=${SBOM_TMP}"

jq \
    --arg name "envoy" \
    --arg version "${VERSION}" \
    --arg purl "pkg:oci/gl-fips-envoy@${VERSION}?arch=${ARCH}" \
    --arg revision "${UPSTREAM_GIT_SHA}" \
    --arg arch "${ARCH}" \
    '.metadata.lifecycles = [{"phase": "post-build"}] |
     .metadata.component = {
       "type": "application",
       "name": $name,
       "version": $version,
       "purl": $purl,
       "properties": [
         {"name": "org.opencontainers.image.revision", "value": $revision},
         {"name": "arch", "value": $arch}
       ]
     }' \
    "${SBOM_TMP}" > "${SBOM_OUT}"

rm "${SBOM_TMP}"
echo "SBOM: ${SBOM_OUT}"
