#!/usr/bin/env bash
# Compile DuckStation and stage it as a self-contained AppDir tree.
#
#   duckstation-build.sh VERSION OUTDIR
#
# VERSION is a stable upstream tag (v0.1-<build>), OUTDIR the build stage's
# /root-out. Called from the duckstation-build stage of the Dockerfile.
#
# Why DuckStation is compiled here instead of unpacked from its AppImage like
# the other emulators: an official Linux build refuses to run at all unless it
# was started from a mounted AppImage. Core::ProcessStartup() (src/core/core.cpp)
# returns false unless $APPIMAGE names an existing file *and* AppRoot sits on a
# FUSE mount, and it leaves the error description empty on every one of those
# paths, so the caller shows a QMessageBox with a title and no body: the session
# just sits there until the broker force-kills it (#210). That gate is compiled in
# by src/scmversion/tag.h defining UPDATER_RELEASE_IS_OFFICIAL, which upstream
# writes in its own release workflow. This build does not write it, so the gate
# is not in the binary, and the build below checks that it stayed out.
#
# Nothing in the source is patched. DuckStation is CC-BY-NC-ND-4.0, which does
# not allow modified builds to be distributed, and that includes the modal an
# unofficial build shows at startup: warnAboutUnofficialBuild()
# (src/duckstation-qt/autoupdaterdialog.cpp) stays, and the image does not
# answer it for the user. The install lives under /home because that is the
# only place upstream honours the dialog's own "Do not show again" box.
set -euo pipefail

version=${1:?a v0.1-* tag}
out=${2:?the /root-out of this stage}
src=/usr/src/duckstation

echo "**** fetch duckstation ${version} ****"
git clone https://github.com/stenzek/duckstation "${src}"
cd "${src}"
git checkout -f "${version}"

# Refuse any tag or override that carries PolyForm-Strict-1.0.0 source or
# licence text, which prohibits redistributing compiled binaries.
if grep -rq "PolyForm-Strict" "${src}/LICENSE" "${src}/src"; then
  echo "duckstation ${version} contains PolyForm-Strict licensed files; refusing to stage" >&2
  exit 1
fi

# Qt, SDL3, FFmpeg, shaderc, spirv-cross and friends come from the same prebuilt
# dependency tree upstream's own release build uses; the checksums are the ones
# committed upstream next to the version pointer.
deps_version=$(cat dep/PREBUILT-VERSION)
mkdir -p dep/prebuilt
cd dep/prebuilt
curl --fail --retry 5 --retry-all-errors -LO \
  "https://github.com/duckstation/dependencies/releases/download/${deps_version}/deps-linux-x64.tar.xz"
sha256sum --check --quiet --ignore-missing ../PREBUILT-SHA256SUMS
tar -xf deps-linux-x64.tar.xz
rm deps-linux-x64.tar.xz
depsdir=$(realpath linux-x64)

# cheat and patch databases, as upstream's release workflow downloads them
cd "${src}/data/resources"
curl --fail --retry 5 --retry-all-errors -LO \
  "https://github.com/duckstation/chtdb/releases/download/latest/cheats.zip"
curl --fail --retry 5 --retry-all-errors -LO \
  "https://github.com/duckstation/chtdb/releases/download/latest/patches.zip"

echo "**** compile duckstation ${version} ****"
mkdir -p "${src}/build"
cd "${src}/build"
# clang and lld, like upstream's release workflow: its CMake switches on the
# compiler, and gcc on this base image is not what they test.
cmake -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_C_COMPILER=clang -DCMAKE_CXX_COMPILER=clang++ \
  -DCMAKE_EXE_LINKER_FLAGS_INIT=-fuse-ld=lld \
  -DCMAKE_MODULE_LINKER_FLAGS_INIT=-fuse-ld=lld \
  -DCMAKE_SHARED_LINKER_FLAGS_INIT=-fuse-ld=lld \
  ..
cmake --build . --parallel "$(nproc)"

echo "**** bundle into an AppDir ****"
cd "${src}"
for tool in linuxdeploy-x86_64 linuxdeploy-plugin-qt-x86_64; do
  curl --fail --retry 5 --retry-all-errors -LO \
    "https://github.com/duckstation/dependencies/releases/download/appimage-tools/${tool}.AppImage"
  chmod +x "${tool}.AppImage"
done

# The same libraries and the same Qt plugin set upstream's
# scripts/appimage/make-appimage.sh passes to linuxdeploy.
manual_libs=(
  libharfbuzz.so libfreetype.so.6 libjpeg.so.62 libpng16.so.16 libsharpyuv.so.0
  libwebpdecoder.so.3 libwebpdemux.so.2 libwebpmux.so.3 libwebp.so.7 libz.so.1 libzip.so.5
  libdiscord-rpc.so libplutosvg.so.0 libshaderc_shared.so libspirv-cross-c-shared.so.0
  libsqlite3.so.3 libSDL3.so.0
  libavcodec.so.63 libavformat.so.63 libavutil.so.61 libswscale.so.10 libswresample.so.7
  libopenh264.so.8
)
extra_libs=()
for lib in "${manual_libs[@]}"; do
  path=$(find "${depsdir}" -name "${lib}" | head -1)
  if [[ ! -f "${path}" ]]; then
    echo "the dependency tree has no ${lib}; check the version upstream builds on" >&2
    exit 1
  fi
  extra_libs+=(--library="${path}")
done

# The prebuilt Qt TIFF plugin is linked against libtiff.so.5, which only exists
# on the Ubuntu 22.04 runners upstream builds on; this base image ships
# libtiff.so.6, and linuxdeploy stops on an unresolvable plugin dependency.
# DuckStation never reads TIFF, so the plugin goes rather than the build.
rm -f "${depsdir}/plugins/imageformats/libqtiff.so"

# Strip the dependency libraries first, which is what upstream does: linuxdeploy
# copies them, and patchelf applied after a strip leaves them crashing on load.
cp -a "${depsdir}" "${depsdir}.bak"
find "${depsdir}" -iname '*.so' -exec strip {} \;

# APPIMAGE_EXTRACT_AND_RUN because a container build has no /dev/fuse, so the
# AppImage tools have to unpack themselves instead of being mounted.
APPIMAGE_EXTRACT_AND_RUN=1 \
EXTRA_QT_MODULES="core;gui;widgets;xcbqpa;waylandcompositor" \
EXTRA_PLATFORM_PLUGINS="libqwayland.so" \
DEPLOY_PLATFORM_THEMES="1" \
LINUXDEPLOY_EXCLUDED_LIBRARIES="libwayland-cursor*;libwayland-egl*" \
QMAKE="${depsdir}/bin/qmake" \
NO_STRIP="1" \
./linuxdeploy-x86_64.AppImage --plugin qt --appdir="${src}/DuckStation.AppDir" \
  --executable="${src}/build/bin/duckstation-qt" "${extra_libs[@]}" \
  --desktop-file=scripts/appimage/org.duckstation.DuckStation.desktop \
  --icon-file=scripts/appimage/org.duckstation.DuckStation.png

# DT_RUNPATH is ignored by dlopen() through the selkies LD_PRELOAD interposers,
# so set RPATH, as upstream does for the same reason.
# shellcheck disable=SC2016  # $ORIGIN is for the loader, not this shell
patchelf --force-rpath --set-rpath '$ORIGIN/../lib' "${src}/DuckStation.AppDir/usr/bin/duckstation-qt"
cp -a build/bin/resources "${src}/DuckStation.AppDir/usr/bin"
rm -fr "${src}/DuckStation.AppDir/usr/bin/translations"
mv "${src}/DuckStation.AppDir/usr/translations" "${src}/DuckStation.AppDir/usr/bin"
cp -a build/bin/translations "${src}/DuckStation.AppDir/usr/bin"
rm -fr "${depsdir}"
mv "${depsdir}.bak" "${depsdir}"

echo "**** stage ****"
mkdir -p "${out}/home" "${out}/opt" "${out}/usr/bin" "${out}/usr/share/webstation/versions.d"
mv "${src}/DuckStation.AppDir" "${out}/home/duckstation"
chmod -R go-w,a+rX "${out}/home/duckstation"
# kept for the paths already in documentation and muscle memory; only the real
# path under /home satisfies the unofficial-build rule, and an exec through this
# symlink resolves to it.
ln -s /home/duckstation "${out}/opt/duckstation"
ln -s /home/duckstation/AppRun "${out}/usr/bin/duckstation-qt"

# The one thing that must never come back: an official build, with the gate that
# no extracted install can satisfy. Checked here because the failure it produces
# in the field is a hung session with no message.
if grep -qa -w -e FLATPAK_ID -e SNAP "${out}/home/duckstation/usr/bin/duckstation-qt"; then
  echo "duckstation was built as an official release; it will refuse to run unpacked" >&2
  exit 1
fi

commit=$(git -C "${src}" rev-parse HEAD)
# Attribution for redistributing upstream's CC BY-NC-ND-4.0 material. The AppImage
# tree upstream ships carries licence text only for its bundled libraries, so
# ship the project's own licence plus exactly what this build is.
install -Dm 644 "${src}/LICENSE" "${out}/home/duckstation/usr/share/doc/duckstation/LICENSE"
printf 'source: https://github.com/stenzek/duckstation\ntag: %s\ncommit: %s\ndeps: %s\n' \
  "${version}" "${commit}" "${deps_version}" > "${out}/home/duckstation/usr/share/doc/duckstation/SOURCE"

echo "source build ${version} commit ${commit} deps ${deps_version}" \
  > "${out}/usr/share/webstation/versions.d/duckstation"
echo "duckstation ${version} (${commit}) staged at ${out}/home/duckstation"
