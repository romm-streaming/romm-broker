# Dolphin, Eden, Cemu, DuckStation and Lichii are compiled from source, which is
# most of the build time, and Lichii is a large release download. CI builds each
# one once per upstream version as its own small image (the *-out stages) and
# passes it in through these; a plain local build leaves them at their defaults
# and builds all five here.
ARG DOLPHIN_IMAGE=dolphin-out
ARG EDEN_IMAGE=eden-out
ARG CEMU_IMAGE=cemu-out
ARG LICHII_IMAGE=lichii-out
ARG DUCKSTATION_IMAGE=duckstation-out

FROM ghcr.io/linuxserver/baseimage-selkies:ubunturesolute AS lichii-build

# Lichii follows its latest GitHub release like the other emulators, with
# guards in docker/scripts/lichii-release.sh: no drafts or prereleases, at least
# a day old, and the tarball must match the sha256 digest GitHub lists for the
# asset. LICHII_VERSION set to a known-good tag skips the lookup.
ARG LICHII_VERSION
RUN --mount=type=secret,id=github_token \
  --mount=type=bind,source=docker/scripts/gh-api.sh,target=/ci/gh-api.sh \
  --mount=type=bind,source=docker/scripts/emulator-version.sh,target=/ci/emulator-version.sh \
  --mount=type=bind,source=docker/scripts/lichii-release.sh,target=/ci/lichii-release.sh \
  --mount=type=bind,source=docker/scripts/lichii-install.sh,target=/ci/lichii-install.sh \
  echo "**** install lichii ****" && \
  LICHII_VERSION=${LICHII_VERSION:-$(/ci/emulator-version.sh lichii)} && \
  LICHII_RELEASE=$(/ci/lichii-release.sh "${LICHII_VERSION}") && \
  LICHII_SHA256=${LICHII_RELEASE#* } && \
  mkdir -p /tmp/lichii /root-out/opt /root-out/usr/share/webstation/versions.d && \
  curl -fsSL -o \
    /tmp/lichii/lichii.tar.gz \
    "https://github.com/zortos293/Lichii/releases/download/${LICHII_VERSION}/lichii-linux-x86_64.tar.gz" && \
  /ci/lichii-install.sh /tmp/lichii/lichii.tar.gz "${LICHII_SHA256}" /root-out/opt/lichii && \
  echo "${LICHII_VERSION} sha256:${LICHII_SHA256}" > /root-out/usr/share/webstation/versions.d/lichii && \
  rm -rf /tmp/lichii

FROM scratch AS lichii-out
COPY --from=lichii-build /root-out/ /

FROM ghcr.io/linuxserver/baseimage-selkies:ubunturesolute AS xbased-build

# xbased is pinned, not looked up: the AppImage must match both the digest
# below and the release's own SHA256SUMS.txt. The pinned digest guards against
# a replaced release asset, which a same-origin SHA256SUMS line cannot. Bump
# both ARGs together.
ARG XBASED_VERSION=1.2.12
ARG XBASED_SHA256=cf0373eb4d874c2f4573498fab08d172918dfddb3b6678b9dce83bfb937411fd
RUN \
  echo "**** install xbased ****" && \
  XBASED_FILE="xbased-${XBASED_VERSION}-x86_64.AppImage" && \
  XBASED_BASE="https://github.com/crazyriddler/xbased/releases/download/v${XBASED_VERSION}" && \
  mkdir -p /tmp/xbased /root-out/opt /root-out/usr/bin /root-out/usr/share/webstation/versions.d && \
  cd /tmp/xbased && \
  curl -fsSL -o "${XBASED_FILE}" "${XBASED_BASE}/${XBASED_FILE}" && \
  curl -fsSL -o SHA256SUMS.txt "${XBASED_BASE}/SHA256SUMS.txt" && \
  echo "${XBASED_SHA256}  ${XBASED_FILE}" | sha256sum -c - && \
  grep -E "^${XBASED_SHA256} [ *]${XBASED_FILE}\$" SHA256SUMS.txt && \
  chmod +x "${XBASED_FILE}" && \
  "./${XBASED_FILE}" --appimage-extract > /dev/null && \
  test -x squashfs-root/AppRun && \
  mv squashfs-root /root-out/opt/xbased && \
  chmod -R go-w,a+rX /root-out/opt/xbased && \
  ln -s /opt/xbased/AppRun /root-out/usr/bin/xbased && \
  echo "v${XBASED_VERSION} sha256:${XBASED_SHA256}" > /root-out/usr/share/webstation/versions.d/xbased && \
  rm -rf /tmp/xbased

FROM scratch AS xbased-out
COPY --from=xbased-build /root-out/ /

FROM ghcr.io/linuxserver/baseimage-selkies:ubunturesolute AS dolphin-build

RUN \
  echo "**** install build deps ****" && \
  apt-get update && \
  apt-get install -y \
    build-essential \
    cmake \
    git \
    libavcodec-dev \
    libavformat-dev \
    libavutil-dev \
    libcurl4-openssl-dev \
    libegl1-mesa-dev \
    libevdev-dev \
    libpulse-dev \
    libqt6svg6-dev \
    libswscale-dev \
    libudev-dev \
    libvulkan-dev \
    libx11-dev \
    libxi-dev \
    libxrandr-dev \
    pkg-config \
    qt6-base-dev \
    qt6-base-private-dev \
    qt6-wayland-dev \
    qt6-wayland-private-dev

ARG DOLPHIN_VERSION
RUN --mount=type=secret,id=github_token \
  --mount=type=bind,source=docker/scripts/gh-api.sh,target=/ci/gh-api.sh \
  --mount=type=bind,source=docker/scripts/emulator-version.sh,target=/ci/emulator-version.sh \
  echo "**** build dolphin ****" && \
  DOLPHIN_VERSION=${DOLPHIN_VERSION:-$(/ci/emulator-version.sh dolphin)} && \
  mkdir /root-out && \
  git clone https://github.com/dolphin-emu/dolphin.git && \
  cd dolphin && \
  echo "**** building dolphin at ${DOLPHIN_VERSION} ****" && \
  git checkout -f ${DOLPHIN_VERSION} && \
  git submodule update --init --recursive && \
  mkdir build && \
  cd build && \
  cmake .. && \
  make -j$(nproc) && \
  make install DESTDIR=/root-out && \
  mkdir -p /root-out/usr/share/webstation/versions.d && \
  echo "${DOLPHIN_VERSION}" > /root-out/usr/share/webstation/versions.d/dolphin

FROM scratch AS dolphin-out
COPY --from=dolphin-build /root-out/ /

FROM ghcr.io/linuxserver/baseimage-selkies:ubunturesolute AS eden-build

RUN \
  echo "**** install build deps ****" && \
  apt-get update && \
  apt-get install -y \
    autoconf \
    cmake \
    g++ \
    gcc \
    git \
    glslang-tools \
    libasound2t64 \
    libavcodec-dev \
    libavfilter-dev \
    libboost-context-dev \
    libboost-fiber-dev \
    libcpp-httplib-dev \
    libcpp-jwt-dev \
    libcubeb-dev \
    libenet-dev \
    libfmt-dev \
    libglu1-mesa-dev \
    libhidapi-dev \
    liblz4-dev \
    libopus-dev \
    libpulse-dev \
    libqt6core5compat6 \
    libquazip1-qt6-dev \
    libsdl2-dev \
    libsimpleini-dev \
    libssl-dev \
    libswscale-dev \
    libtool \
    libudev-dev \
    libusb-1.0-0-dev \
    libva-dev \
    libvdpau-dev \
    libvulkan-dev \
    libxcb-icccm4 \
    libxcb-image0 \
    libxcb-keysyms1 \
    libxcb-render-util0 \
    libxcb-xinerama0 \
    libxcb-xkb1 \
    libxext-dev \
    libxkbcommon-x11-0 \
    libzstd-dev \
    mesa-common-dev \
    nasm \
    ninja-build \
    nlohmann-json3-dev \
    patch \
    pkg-config \
    qt6-base-private-dev \
    qt6-charts-dev \
    qt6-multimedia-dev \
    qt6-tools-dev \
    qt6-webengine-dev \
    spirv-headers \
    spirv-tools \
    spirv-tools-dev \
    vulkan-utility-libraries-dev \
    zlib1g-dev

ARG EDEN_VERSION
RUN --mount=type=bind,source=docker/scripts/emulator-version.sh,target=/ci/emulator-version.sh \
  echo "**** build eden ****" && \
  mkdir -p /root-out/usr/bin && \
  mkdir -p /root-out/usr/share/icons/hicolor/scalable/apps/ && \
  EDEN_VERSION=${EDEN_VERSION:-$(/ci/emulator-version.sh eden)} && \
  git clone https://git.eden-emu.dev/eden-emu/eden.git && \
  cd eden/ && \
  git checkout -f ${EDEN_VERSION} && \
  cmake -B build -GNinja \
    -DCMAKE_INSTALL_PREFIX=/usr \
    -DCMAKE_BUILD_TYPE=None \
    -DCMAKE_C_FLAGS="-march=x86-64-v3 -O2" \
    -DCMAKE_CXX_FLAGS="-march=x86-64-v3 -O2" \
    -DUSE_DISCORD_PRESENCE=ON \
    -DYUZU_ENABLE_LTO=OFF \
    -DYUZU_USE_CPM=OFF \
    -DCPM_USE_LOCAL_PACKAGES=ON \
    -DYUZU_USE_BUNDLED_FFMPEG=OFF \
    -DYUZU_USE_BUNDLED_SDL2=OFF \
    -DYUZU_USE_EXTERNAL_SDL2=OFF \
    -DYUZU_USE_BUNDLED_QT=OFF \
    -DENABLE_QT_TRANSLATION=ON \
    -DYUZU_USE_QT_MULTIMEDIA=ON \
    -DYUZU_USE_QT_WEB_ENGINE=ON \
    -Dhttplib_FORCE_BUNDLED=ON \
    -DTITLE_BAR_FORMAT_RUNNING="eden | ${EDEN_VERSION} {}" \
    -DTITLE_BAR_FORMAT_IDLE="eden ${EDEN_VERSION} {}" \
    -DYUZU_TESTS=OFF \
    -DDYNARMIC_TESTS=OFF \
    -DBUILD_TESTING=OFF \
    -Wno-dev && \
  cmake --build build && \
  mv \
    build/bin/* \
    /root-out/usr/bin/ && \
  mv \
    dist/icon_variations/base.svg \
    /root-out/usr/share/icons/hicolor/scalable/apps/dev.eden_emu.eden.svg && \
  mkdir -p /root-out/usr/share/webstation/versions.d && \
  echo "${EDEN_VERSION}" > /root-out/usr/share/webstation/versions.d/eden

FROM scratch AS eden-out
COPY --from=eden-build /root-out/ /

FROM ghcr.io/linuxserver/baseimage-selkies:ubunturesolute AS cemu-build

RUN \
  echo "**** install build deps ****" && \
  apt-get update && \
  apt-get install -y \
    build-essential \
    cmake \
    freeglut3-dev \
    git \
    libbluetooth-dev \
    libboost-dev \
    libboost-filesystem-dev \
    libboost-nowide-dev \
    libboost-program-options-dev \
    libcubeb-dev \
    libcurl4-openssl-dev \
    libglm-dev \
    libfmt-dev \
    libgtk-3-dev \
    libhidapi-dev \
    libpng-dev \
    libpugixml-dev \
    libpulse-dev \
    libsdl2-dev \
    libssl-dev \
    libusb-1.0-0-dev \
    libwayland-dev \
    libwxgtk3.2-dev \
    libx11-dev \
    libzip-dev \
    libzstd-dev \
    nasm \
    ninja-build \
    pkg-config \
    python3 \
    rapidjson-dev \
    wayland-protocols \
    zlib1g-dev

ARG CEMU_VERSION
RUN --mount=type=secret,id=github_token \
  --mount=type=bind,source=docker/scripts/gh-api.sh,target=/ci/gh-api.sh \
  --mount=type=bind,source=docker/scripts/emulator-version.sh,target=/ci/emulator-version.sh \
  echo "**** build cemu ****" && \
  CEMU_VERSION=${CEMU_VERSION:-$(/ci/emulator-version.sh cemu)} && \
  mkdir -p /root-out/usr/bin && \
  mkdir -p /root-out/usr/share/Cemu && \
  mkdir -p /root-out/usr/share/icons/hicolor/128x128/apps && \
  git clone https://github.com/KhronosGroup/glslang.git && \
  cd glslang && \
  git checkout -f 14.2.0 && \
  ./update_glslang_sources.py && \
  cmake -S . -B build \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_CXX_FLAGS="-include cstdint" \
    -DCMAKE_POSITION_INDEPENDENT_CODE=ON \
    -G Ninja && \
  cmake --build build && \
  cmake --install build && \
  cd .. && \
  git clone https://github.com/cemu-project/Cemu.git && \
  cd Cemu && \
  echo "**** building cemu at ${CEMU_VERSION} ****" && \
  git checkout -f ${CEMU_VERSION} && \
  git submodule update --init --recursive \
    dependencies/cubeb \
    dependencies/ih264d \
    dependencies/imgui \
    dependencies/Vulkan-Headers \
    dependencies/ZArchive && \
  mkdir -p /usr/lib/x86_64-linux-gnu/cmake/hidapi && \
  printf '%s\n' \
    'add_library(hidapi::hidapi SHARED IMPORTED)' \
    'set_target_properties(hidapi::hidapi PROPERTIES' \
    '  IMPORTED_LOCATION "/usr/lib/x86_64-linux-gnu/libhidapi-hidraw.so"' \
    '  INTERFACE_INCLUDE_DIRECTORIES "/usr/include/hidapi")' \
    > /usr/lib/x86_64-linux-gnu/cmake/hidapi/hidapiConfig.cmake && \
  sed -i \
    's/set(CMAKE_INTERPROCEDURAL_OPTIMIZATION_RELEASE ON)/set(CMAKE_INTERPROCEDURAL_OPTIMIZATION_RELEASE OFF)/' \
    CMakeLists.txt && \
  cmake -S . -B build \
    -DCMAKE_BUILD_TYPE=release \
    -DCMAKE_C_COMPILER=/usr/bin/gcc \
    -DCMAKE_CXX_COMPILER=/usr/bin/g++ \
    -DCMAKE_MAKE_PROGRAM=/usr/bin/ninja \
    -DCMAKE_POLICY_VERSION_MINIMUM=3.5 \
    -DENABLE_DISCORD_RPC=OFF \
    -DENABLE_FERAL_GAMEMODE=OFF \
    -DENABLE_VCPKG=OFF \
    -G Ninja && \
  cmake --build build && \
  cp -r \
    bin/* \
    /root-out/usr/share/Cemu/ && \
  mv \
    /root-out/usr/share/Cemu/Cemu_release \
    /root-out/usr/bin/Cemu && \
  cp \
    dist/linux/info.cemu.Cemu.png \
    /root-out/usr/share/icons/hicolor/128x128/apps/info.cemu.Cemu.png && \
  mkdir -p /root-out/usr/share/webstation/versions.d && \
  echo "${CEMU_VERSION}" > /root-out/usr/share/webstation/versions.d/cemu

FROM scratch AS cemu-out
COPY --from=cemu-build /root-out/ /

FROM ghcr.io/linuxserver/baseimage-selkies:ubunturesolute AS duckstation-build

# Why DuckStation is the one emulator that is compiled rather than unpacked from
# its AppImage: official Linux builds refuse to run unpacked at all, and say so
# with an empty dialog that hangs the session. docker/scripts/duckstation-build.sh
# holds the details (#210).
RUN \
  echo "**** install build deps ****" && \
  apt-get update && \
  apt-get install -y --no-install-recommends \
    build-essential \
    clang \
    lld \
    cmake \
    curl \
    extra-cmake-modules \
    git \
    jq \
    libasound2-dev \
    libcurl4-openssl-dev \
    libdbus-1-dev \
    libdecor-0-dev \
    libegl-dev \
    libevdev-dev \
    libfontconfig-dev \
    libfreetype-dev \
    libgtk-3-dev \
    libgudev-1.0-dev \
    libharfbuzz-dev \
    libinput-dev \
    libopengl-dev \
    libpipewire-0.3-dev \
    libpulse-dev \
    libssl-dev \
    libudev-dev \
    libva-dev \
    libwayland-dev \
    libx11-dev \
    libx11-xcb-dev \
    libxcb1-dev \
    libxcb-composite0-dev \
    libxcb-cursor-dev \
    libxcb-damage0-dev \
    libxcb-glx0-dev \
    libxcb-icccm4-dev \
    libxcb-image0-dev \
    libxcb-keysyms1-dev \
    libxcb-present-dev \
    libxcb-randr0-dev \
    libxcb-render0-dev \
    libxcb-render-util0-dev \
    libxcb-shape0-dev \
    libxcb-shm0-dev \
    libxcb-sync-dev \
    libxcb-util-dev \
    libxcb-xfixes0-dev \
    libxcb-xinput-dev \
    libxcb-xkb-dev \
    libxext-dev \
    libxkbcommon-x11-dev \
    libxrandr-dev \
    libxss-dev \
    nasm \
    ninja-build \
    patchelf \
    pkg-config \
    zlib1g-dev

ARG DUCKSTATION_VERSION
RUN --mount=type=secret,id=github_token \
  --mount=type=bind,source=docker/scripts/gh-api.sh,target=/ci/gh-api.sh \
  --mount=type=bind,source=docker/scripts/emulator-version.sh,target=/ci/emulator-version.sh \
  --mount=type=bind,source=docker/scripts/duckstation-build.sh,target=/ci/duckstation-build.sh \
  mkdir /root-out && \
  /ci/duckstation-build.sh "${DUCKSTATION_VERSION:-$(/ci/emulator-version.sh duckstation)}" /root-out

FROM scratch AS duckstation-out
COPY --from=duckstation-build /root-out/ /

# Whichever the *_IMAGE args picked: a stage above, or a prebuilt image.
FROM ${DOLPHIN_IMAGE} AS dolphin
FROM ${EDEN_IMAGE} AS eden
FROM ${CEMU_IMAGE} AS cemu
FROM ${LICHII_IMAGE} AS lichii
FROM ${DUCKSTATION_IMAGE} AS duckstation

# runtime stage
FROM ghcr.io/linuxserver/baseimage-selkies:ubunturesolute

ENV TITLE="Webstation" \
    SELKIES_RATE_CONTROL_MODE=cbr \
    SELKIES_FRAMERATE="60,30-60" \
    PIXELFLUX_WAYLAND=true \
    SUBFOLDER="/streaming/" \
    DOOMWADDIR="/config"

# ES-DE is pinned, not looked up: its package host has no listing to query.
# The digest guards against a replaced file. Bump both ARGs together.
ARG ESDE_VERSION=3.5.0
ARG ESDE_SHA256=abc2999a12385f85775bd3f986fa891c76b69df3791f7c12e4c783cf3c3630f5

RUN --mount=type=secret,id=github_token --mount=type=bind,source=docker/scripts/gh-api.sh,target=/gh-api \
  mkdir -p /usr/share/webstation/versions.d && \
  echo "**** add icon ****" && \
  curl -o \
    /usr/share/selkies/www/icon.png \
    https://raw.githubusercontent.com/linuxserver/docker-templates/master/linuxserver.io/img/webstation-logo.png && \
  echo "**** install base packages ****" && \
  add-apt-repository ppa:xtradeb/apps && \
  apt-get update && \
  add-apt-repository ppa:xtradeb/play && \
  apt-get update && \
  DEBIAN_FRONTEND=noninteractive \
  apt-get install --no-install-recommends -y \
    chromium \
    darkplaces \
    dbus-x11 \
    eduke32 \
    eduke32-shareware-episode \
    featherpad \
    gnome-keyring \
    libsdl2-2.0-0 \
    jstest-gtk \
    libavcodec62 \
    libbluetooth3 \
    libboost-context1.90.0 \
    libboost-filesystem1.90.0 \
    libboost-nowide1.90.0 \
    libboost-program-options1.90.0 \
    libcubeb0 \
    libenet7 \
    libfaad2 \
    libfmt10 \
    libgl1 \
    libglu1-mesa \
    libgtk-3-0t64 \
    libgtk-3-common \
    libhidapi-hidraw0 \
    liblz4-1 \
    libopenal1 \
    libopus0 \
    libpipewire-0.3 \
    libpugixml1v5 \
    libqt6charts6 \
    libqt6multimedia6 \
    libqt6svg6 \
    libqt6webenginewidgets6 \
    libquazip1-qt6-1t64 \
    libsdl2-2.0-0 \
    libsdl2-net-2.0-0 \
    libshaderc1 \
    libsimpleini1t64 \
    libslirp0 \
    libssl3t64 \
    libusb-1.0-0 \
    libwxgtk-gl3.2-1t64 \
    libwxgtk3.2-1t64 \
    libxcb-cursor0 \
    libzip5 \
    libzstd1 \
    nginx \
    nodejs \
    p7zip-full \
    papirus-icon-theme \
    pcmanfm-qt \
    python3 \
    python3-dbus \
    python3-gi \
    python3-pip \
    qt6-wayland \
    qemu-utils \
    unrar \
    zenity && \
  echo "**** chromium wrapper ****" && \
  mv \
    /usr/bin/chromium \
    /usr/bin/chromium-browser && \
  echo "**** install pcsx2 ****" && \
  # Temporary noble fallback for pcsx2-patches: remove once
  # ppa:pcsx2-team/pcsx2-daily publishes pcsx2-patches for Ubuntu 26.04 (resolute).
  add-apt-repository ppa:pcsx2-team/pcsx2-daily && \
  apt-get update && \
  if ! command -v setcap >/dev/null 2>&1; then \
    DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y libcap2-bin; \
  fi && \
  if apt-cache show pcsx2-patches 2>/dev/null | grep -q '^Filename:'; then \
    DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y pcsx2-stable; \
  else \
    PCSX2_PPA_BASE="https://ppa.launchpadcontent.net/pcsx2-team/pcsx2-daily/ubuntu" && \
    PCSX2_ARCH="$(dpkg --print-architecture)" && \
    PCSX2_PATCHES_META="$(curl -fsSL "${PCSX2_PPA_BASE}/dists/noble/main/binary-${PCSX2_ARCH}/Packages.gz" \
      | python3 -c 'import gzip, sys; data = gzip.decompress(sys.stdin.buffer.read()).decode("utf-8"); stanzas = [s for s in data.strip().split("\n\n") if any(line == "Package: pcsx2-patches" for line in s.splitlines())]; fields = dict(line.split(": ", 1) for line in stanzas[-1].splitlines() if ": " in line) if stanzas else {}; fn, sha = fields.get("Filename", ""), fields.get("SHA256", ""); assert fn.startswith("pool/") and fn.endswith(".deb") and ".." not in fn and not any(c.isspace() for c in fn), f"bad pcsx2-patches Filename: {fn!r}"; assert len(sha) == 64 and all(c in "0123456789abcdef" for c in sha.lower()), f"bad pcsx2-patches SHA256: {sha!r}"; print(f"{sha} {fn}")')" && \
    PCSX2_PATCHES_SHA256="${PCSX2_PATCHES_META%% *}" && \
    PCSX2_PATCHES_FILE="${PCSX2_PATCHES_META#* }" && \
    curl -fsSL -o /tmp/pcsx2-patches.deb "${PCSX2_PPA_BASE}/${PCSX2_PATCHES_FILE}" && \
    printf '%s  /tmp/pcsx2-patches.deb\n' "${PCSX2_PATCHES_SHA256}" | sha256sum -c - && \
    DEBIAN_FRONTEND=noninteractive apt-get install --no-install-recommends -y \
      /tmp/pcsx2-patches.deb \
      pcsx2-stable && \
    rm -f /tmp/pcsx2-patches.deb; \
  fi && \
  if [ -n "$(getcap /usr/bin/pcsx2-qt)" ]; then \
    setcap -r /usr/bin/pcsx2-qt; \
  fi && \
  printf '%s\n' \
    'import errno, os, sys' \
    'try:' \
    '    os.getxattr("/usr/bin/pcsx2-qt", "security.capability")' \
    'except OSError as exc:' \
    '    if exc.errno == errno.ENODATA:' \
    '        sys.exit(0)' \
    '    raise' \
    'sys.exit("security.capability xattr still present on /usr/bin/pcsx2-qt")' \
    | python3 - && \
  test -x /usr/bin/pcsx2-qt && \
  test ! -e /usr/games/pcsx2-qt && \
  test -f /usr/share/PCSX2/resources/patches.zip && \
  echo "**** install ppsspp ****" && \
  add-apt-repository ppa:xuzhen666/ppsspp && \
  apt-get update && \
  apt-get install --no-install-recommends -y \
    ppsspp && \
  echo "**** install mame ****" && \
  add-apt-repository ppa:c.falco/mame && \
  apt-get update && \
  apt-get install --no-install-recommends -y \
    mame && \
  echo "**** install retroarch ****" && \
  add-apt-repository ppa:libretro/stable && \
  apt-get update && \
  apt-get install --no-install-recommends -y \
    libretro-core-info \
    retroarch \
    retroarch-assets \
    unzip \
    xz-utils && \
  curl -o \
    /tmp/autoconfig.zip \
    https://buildbot.libretro.com/assets/frontend/autoconfig.zip && \
  mkdir -p /usr/share/libretro/autoconfig && \
  unzip \
    /tmp/autoconfig.zip \
    -d /usr/share/libretro/autoconfig && \
  echo "**** install azahar ****" && \
  AZAHAR_URL=$(/gh-api "repos/azahar-emu/azahar/releases/latest" \
    | jq -er '.assets[] | select(.name == "azahar.AppImage") | .browser_download_url') && \
  echo "${AZAHAR_URL}" > /usr/share/webstation/versions.d/azahar && \
  curl -o \
    /tmp/azahar.app -L \
    "${AZAHAR_URL}" && \
  cd /tmp && \
  chmod +x azahar.app && \
  ./azahar.app --appimage-extract && \
  mv \
    squashfs-root \
    /opt/azahar && \
  ln -s \
    /opt/azahar/AppRun \
    /usr/bin/azahar && \
  echo "**** install dosbox ****" && \
  if [ -z ${DSTAGING_VERSION+x} ]; then \
    DSTAGING_VERSION=$(/gh-api "repos/dosbox-staging/dosbox-staging/releases/latest" \
    | jq -er '.tag_name'); \
  fi && \
  echo "${DSTAGING_VERSION}" > /usr/share/webstation/versions.d/dosbox-staging && \
  curl -o \
    /tmp/dosbox.tar.xz -L \
    "https://github.com/dosbox-staging/dosbox-staging/releases/download/${DSTAGING_VERSION}/dosbox-staging-linux-x86_64-${DSTAGING_VERSION}.tar.xz" && \
  mkdir /opt/dosbox && \
  tar xf \
    /tmp/dosbox.tar.xz -C \
    /opt/dosbox --strip-components=1 && \
  echo "**** install flycast ****" && \
  FLYCAST_URL=$(/gh-api "repos/flyinghead/flycast/releases/latest" \
    | jq -er '.assets[] | select(.name | endswith(".AppImage")) | .browser_download_url') && \
  echo "${FLYCAST_URL}" > /usr/share/webstation/versions.d/flycast && \
  curl -o \
    /tmp/fly.app -L \
    "${FLYCAST_URL}" && \
  cd /tmp && \
  chmod +x fly.app && \
  ./fly.app --appimage-extract && \
  mv \
    squashfs-root \
    /opt/flycast && \
  ln -s \
    /opt/flycast/AppRun \
    /usr/bin/flycast && \
  echo "**** install supermodel ****" && \
  SUPERMODEL_ASSET=$(/gh-api "repos/trzy/Supermodel/releases/latest" \
    | jq -er 'first(.assets[] | select(.name | endswith("-linux.tar.gz")) | "\(.digest | select(startswith("sha256:")) | ltrimstr("sha256:")) \(.browser_download_url)")') && \
  SUPERMODEL_URL="${SUPERMODEL_ASSET#* }" && \
  echo "${SUPERMODEL_URL}" > /usr/share/webstation/versions.d/supermodel && \
  curl -fsSL "${SUPERMODEL_URL}" -o /tmp/supermodel.tar.gz && \
  echo "${SUPERMODEL_ASSET%% *}  /tmp/supermodel.tar.gz" | sha256sum -c - && \
  mkdir -p /opt/supermodel && \
  tar -xzf /tmp/supermodel.tar.gz --no-same-owner --strip-components=1 -C /opt/supermodel && \
  test -x /opt/supermodel/supermodel && \
  rm /tmp/supermodel.tar.gz && \
  echo "**** install gzdoom ****" && \
  GZDOOM_URL=$(/gh-api "repos/ZDoom/gzdoom/releases/latest" \
    | jq -er '.assets[] | select(.name | endswith("_amd64.deb")) | .browser_download_url') && \
  echo "${GZDOOM_URL}" > /usr/share/webstation/versions.d/gzdoom && \
  curl -o \
    /tmp/gzdoom.deb -L \
    "${GZDOOM_URL}" && \
  cd /tmp && \
  apt install -y \
    ./gzdoom.deb && \
  FREEDOOM_URL=$(/gh-api "repos/freedoom/freedoom/releases/latest" \
    | jq -er '.assets[] | select(.name | startswith("freedoom-") and endswith(".zip")) | .browser_download_url') && \
  echo "${FREEDOOM_URL}" > /usr/share/webstation/versions.d/freedoom && \
  curl -o \
    /tmp/freedoom.zip -L \
    "${FREEDOOM_URL}" && \
  unzip freedoom.zip && \
  mv \
    freedoom*/freedoom1.wad \
    /defaults/ && \
  echo "**** quake shareware ****" && \
  curl -o \
    /pak0.pak -L \
    https://github.com/pweil-/origin-quake/raw/refs/heads/master/id1/pak0.pak && \
  echo "**** install melonds ****" && \
  MELONDS_VERSION=$(/gh-api "repos/melonDS-emu/melonDS/releases/latest" \
    | jq -er '.tag_name') && \
  echo "${MELONDS_VERSION}" > /usr/share/webstation/versions.d/melonds && \
  curl -o \
    /tmp/melon.zip -L \
    "https://github.com/melonDS-emu/melonDS/releases/download/${MELONDS_VERSION}/melonDS-${MELONDS_VERSION}-ubuntu-x86_64.zip" && \
  cd /tmp && \
  unzip melon.zip && \
  mv \
    melonDS \
    /usr/bin && \
  echo "**** install xenia-edge ****" && \
  XENIA_JSON=$(/gh-api "repos/has207/xenia-edge/releases/latest") && \
  XENIA_VERSION=$(printf '%s' "${XENIA_JSON}" | jq -er '.tag_name') && \
  XENIA_URL=$(printf '%s' "${XENIA_JSON}" \
    | jq -er '.assets[] | select(.name | endswith("_linux.AppImage")) | .browser_download_url') && \
  echo "${XENIA_VERSION}" > /usr/share/webstation/versions.d/xenia-edge && \
  curl -fsSL -o \
    /tmp/xenia.app \
    "${XENIA_URL}" && \
  cd /tmp && \
  chmod +x xenia.app && \
  ./xenia.app --appimage-extract && \
  mv \
    squashfs-root \
    /opt/xenia && \
  ln -s \
    /opt/xenia/AppRun \
    /usr/bin/xenia && \
  echo "**** install modrinth ****" && \
  MODRINTH_VERSION=$(/gh-api "repos/modrinth/code/releases/latest" \
    | jq -er '.tag_name') && \
  echo "${MODRINTH_VERSION}" > /usr/share/webstation/versions.d/modrinth && \
  curl -o \
    /tmp/modrinth.deb -L \
    "https://launcher-files.modrinth.com/versions/$(echo ${MODRINTH_VERSION}| sed 's/^v//g')/linux/Modrinth%20App_$(echo ${MODRINTH_VERSION}| sed 's/^v//g')_amd64.deb" && \
  apt-get install -y \
    /tmp/modrinth.deb && \
  echo "**** install rpcs3 ****" && \
  RPCS3_URL=$(/gh-api "repos/RPCS3/rpcs3-binaries-linux/releases/latest" \
    | jq -er '.assets[] | select(.name | endswith("_linux64.AppImage")) | .browser_download_url') && \
  echo "${RPCS3_URL}" > /usr/share/webstation/versions.d/rpcs3 && \
  curl -o \
    /tmp/rpcs3.app -L \
    "${RPCS3_URL}" && \
  cd /tmp && \
  chmod +x rpcs3.app && \
  ./rpcs3.app --appimage-extract && \
  mv \
    AppDir \
    /opt/rpcs3 && \
  ln -s \
    /opt/rpcs3/AppRun \
    /usr/bin/rpcs3 && \
  echo "**** install scummvm ****" && \
  apt-get install -y \
    scummvm && \
  echo "**** install xemu ****" && \
  mkdir /tmp/xemu && \
  XEMU_URL=$(/gh-api "repos/xemu-project/xemu/releases" \
    | jq -er 'first(.[].assets[] | select(.name | endswith("-x86_64.AppImage") and (contains("dbg") | not)) | .browser_download_url)') && \
  echo "${XEMU_URL}" > /usr/share/webstation/versions.d/xemu && \
  curl -o \
    /tmp/xemu/xemu.app -L \
    "${XEMU_URL}" && \
  cd /tmp/xemu && \
  chmod +x xemu.app && \
  ./xemu.app --appimage-extract && \
  mv \
    squashfs-root \
    /opt/xemu && \
  ln -s \
    /opt/xemu/AppRun \
    /usr/bin/xemu && \
 echo "**** install esde ****" && \
  mkdir /tmp/esde && \
  echo "${ESDE_VERSION} sha256:${ESDE_SHA256}" > /usr/share/webstation/versions.d/es-de && \
  curl -fo \
    /tmp/esde/esde.app -L \
    "https://packages.es-de.org/release/${ESDE_VERSION}/ES-DE_x64.AppImage" && \
  echo "${ESDE_SHA256}  /tmp/esde/esde.app" | sha256sum -c - && \
  cd /tmp/esde && \
  chmod +x esde.app && \
  ./esde.app --appimage-extract && \
  mv \
    AppDir \
    /opt/esde && \
  echo "**** install shadps4qt ****" && \
  mkdir /tmp/shadps4 && \
  SHADPS4_VERSION=$(/gh-api "repos/shadps4-emu/shadps4-qtlauncher/releases" \
    | jq -er '.[0].tag_name') && \
  echo "${SHADPS4_VERSION}" > /usr/share/webstation/versions.d/shadps4-qtlauncher && \
  SHORT_VERSION=$(echo "$SHADPS4_VERSION" | sed 's/shadPS4QtLauncher-//' | cut -c 1-18) && \
  curl -o \
    /tmp/shadps4/shad.zip -L \
    "https://github.com/shadps4-emu/shadps4-qtlauncher/releases/download/${SHADPS4_VERSION}/shadPS4QtLauncher-linux-qt-${SHORT_VERSION}.zip" && \
  cd /tmp/shadps4 && \
  unzip shad.zip && \
  chmod +x shadPS4QtLauncher-qt.AppImage && \
  ./shadPS4QtLauncher-qt.AppImage --appimage-extract && \
  mv \
    squashfs-root \
    /opt/shadps4 && \
  PKG_URL=$(/gh-api "repos/AzaharPlus/shadPS4Plus/releases/latest" \
    | jq -er '.assets[] | select(.name | endswith("-linux.zip")) | .browser_download_url') && \
  echo "${PKG_URL}" > /usr/share/webstation/versions.d/shadps4-pkg-extractor && \
  curl -o \
    /tmp/pkg.zip -L \
    "${PKG_URL}" && \
  cd /tmp && \
  unzip pkg.zip && \
  cd ShadPs4Plus-PkgExtractor* && \
  chmod +x pkg_extractor.AppImage && \
  ./pkg_extractor.AppImage --appimage-extract && \
  mv \
    squashfs-root/usr/bin/pkg_extractor \
    /usr/local/bin/ && \
  echo "**** install flips ****" && \
  mkdir /tmp/flips && \
  FLIPS_URL=$(/gh-api "repos/Alcaro/Flips/releases/latest" \
    | jq -er '.assets[] | select(.name | endswith("-linux.zip")) | .browser_download_url') && \
  echo "${FLIPS_URL}" > /usr/share/webstation/versions.d/flips && \
  curl -o \
    /tmp/flips/flips.zip -L \
    "${FLIPS_URL}" && \
  cd /tmp/flips && \
  unzip flips.zip && \
  mv \
    flips \
    /usr/local/bin/ && \
  chmod +x \
    /usr/local/bin/flips && \
  echo "**** make extracted appimages readable by abc ****" && \
  chmod -R a+rX /opt && \
  echo "**** cleanup ****" && \
  apt-get autoclean && \
  rm -rf \
    /config/.cache \
    /config/.launchpadlib \
    /config/.npm \
    /tmp/* \
    /usr/share/applications/debian-uxterm.desktop \
    /usr/share/applications/debian-xterm.desktop \
    /usr/share/applications/foot-server.desktop \
    /usr/share/applications/footclient.desktop \
    /usr/share/applications/pcmanfm-qt-desktop-pref.desktop \
    /usr/share/applications/st.desktop \
    /var/lib/apt/lists/* \
    /var/tmp/* 

# Declared after the emulator layer so a new version or build date does not
# invalidate it.
ARG BUILD_DATE
ARG VERSION=local
ARG VCS_REF
LABEL build_version="romm-webstation version:- ${VERSION} Build-date:- ${BUILD_DATE}"
LABEL maintainer="thelamer"
LABEL org.opencontainers.image.title="romm-webstation"
LABEL org.opencontainers.image.version="${VERSION}"
LABEL org.opencontainers.image.revision="${VCS_REF}"
LABEL org.opencontainers.image.created="${BUILD_DATE}"
LABEL org.opencontainers.image.source="https://github.com/romm-streaming/romm-broker"
LABEL org.opencontainers.image.documentation="https://romm-streaming.github.io/romm-broker/"
LABEL io.romm-streaming.webstation.broker-ref="${VERSION}"

# The broker and the room frontend come from this repository, not a release
# tarball, so the image always carries the commit it was built from. A layer
# of its own: a broker change does not reinstall the emulators above.
RUN --mount=type=bind,source=pyproject.toml,target=/src/pyproject.toml \
  --mount=type=bind,source=webstation_broker,target=/src/webstation_broker \
  --mount=type=bind,source=frontend,target=/src/frontend \
  echo "**** install broker ****" && \
  mkdir -p /tmp/broker && \
  cp -r /src/. /tmp/broker/ && \
  echo "${VERSION}" > /usr/share/webstation/versions.d/romm-broker && \
  echo "opentelemetry-api<1.46" > /tmp/broker-constraints.txt && \
  pip install -c /tmp/broker-constraints.txt /tmp/broker --break-system-packages && \
  cd /tmp/broker/frontend && \
  npm install && \
  SUBFOLDER=/streaming/ npm run build && \
  mkdir -p /usr/share/webstation-broker && \
  cp -r dist /usr/share/webstation-broker/www && \
  printf '%s\n' \
    "Image:        romm-webstation ${VERSION}" \
    "romm-broker:  ${VERSION}" \
    "Build date:   ${BUILD_DATE}" \
    > /build_version && \
  echo "**** cleanup ****" && \
  rm -rf \
    /config/.cache \
    /config/.npm \
    /tmp/*

# add local files and files from build stages
COPY --from=cemu / /
COPY --from=dolphin / /
COPY --from=duckstation / /
COPY --from=eden / /
COPY --from=lichii / /
COPY --from=xbased-out / /
COPY docker/root /

# ports and volumes
EXPOSE 3001
VOLUME /config
