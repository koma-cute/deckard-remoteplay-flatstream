# Sourced by startplasma-wayland (~/.config/plasma-workspace/env/), installed by flatstream.
# The Frame's desktop app (steamos-nested-desktop) runs KWin as an X11 window inside
# gamescope, on Steam's own Xwayland :0 because Steam launches it with its DISPLAY. Steam's
# Remote Play cursor tracking assumes a launched app's window is on gamescope's app Xwayland
# (the last one, :1, where games run), so it streamed :1's idle default cursor instead of
# KDE's. Putting KWin's window on :1 like a game makes Steam send KDE's real cursor.
# Only for the nested session: its XDG_RUNTIME_DIR is .../nested_plasma.
case $XDG_RUNTIME_DIR in
*/nested_plasma) export DISPLAY=:1 ;;
esac
