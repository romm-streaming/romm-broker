#!/usr/bin/env bash
# selkies-session

# Default files
if [ ! -f "${HOME}"/Desktop/pcsx2-qt.desktop ]; then
  mkdir -p "${HOME}"/Desktop
  cp /defaults/desktop/* "${HOME}"/Desktop
  sudo cp /defaults/desktop/* /usr/share/applications/
  chmod +x "${HOME}"/Desktop/*.desktop
fi

if [ -f "${HOME}/Desktop/pcsx2-qt.desktop" ] && grep -q '^Exec=/usr/games/pcsx2-qt$' "${HOME}/Desktop/pcsx2-qt.desktop"; then
  cp /defaults/desktop/pcsx2-qt.desktop "${HOME}/Desktop/pcsx2-qt.desktop"
  chmod +x "${HOME}/Desktop/pcsx2-qt.desktop"
fi

# selkies-wm is built into selkies; the session only has to stay alive
exec sleep infinity
