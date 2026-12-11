#!/usr/bin/env bash
#
# 用法:
#   app/build.sh [-o 输出目录] [-i]
# 选项:
#   -o 目录   .app 输出目录，默认 <仓库>/dist（已被 .gitignore 忽略）
#   -i        构建后安装到 $HOME/Applications/UniOne.app（默认不安装）
# 产物: <输出目录>/UniOne.app（swiftc 编译 -> 组装 Contents -> codesign --force -s - ad-hoc）
# 仅依赖 Command Line Tools 的 swiftc/codesign，兼容 macOS bash 3.2。
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/.." && pwd)"
OUT="$REPO/dist"
INSTALL=0
while getopts "o:ih" opt; do
  case "$opt" in
    o) OUT="$OPTARG" ;;
    i) INSTALL=1 ;;
    *) sed -n '3,9p' "$0"; exit 2 ;;
  esac
done

[ "$(uname -s)" = "Darwin" ] || { echo "错误：仅支持 macOS" >&2; exit 1; }
command -v swiftc >/dev/null || { echo "错误：找不到 swiftc（请安装 Command Line Tools）" >&2; exit 1; }

APP="$OUT/UniOne.app"
VERSION="1.0.0"
rm -rf "$APP"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"

echo "编译 Swift ..."
swiftc -O -o "$APP/Contents/MacOS/UniOne" \
  -framework AppKit -framework WebKit -framework UserNotifications \
  "$HERE/L10n.swift" "$HERE/Config.swift" "$HERE/CtlSupervisor.swift" "$HERE/CtlClient.swift" \
  "$HERE/StatusController.swift" "$HERE/SettingsWindow.swift" "$HERE/main.swift"

# 生成应用图标 AppIcon.icns（系统通知、访达、程序坞显示用）。
# 生成失败不阻断构建，只是没有图标。
echo "生成图标 ..."
ICONSET="$(mktemp -d "${TMPDIR:-/tmp}/unione-icon.XXXXXX")/AppIcon.iconset"
if swift "$HERE/IconGen.swift" "$ICONSET" && iconutil -c icns "$ICONSET" -o "$APP/Contents/Resources/AppIcon.icns"; then
  :
else
  echo "警告：图标生成失败，应用将没有图标" >&2
fi
rm -rf "$(dirname "$ICONSET")"

# Info.plist：写入仓库根与版本（仓库路径含特殊字符时用 | 之外的分隔符会出错，这里路径不含 |）
sed -e "s|@REPO_ROOT@|$REPO|g" -e "s|@VERSION@|$VERSION|g" "$HERE/Info.plist" > "$APP/Contents/Info.plist"
plutil -lint "$APP/Contents/Info.plist" >/dev/null
printf 'APPL????' > "$APP/Contents/PkgInfo"

echo "ad-hoc 签名 ..."
codesign --force --deep -s - "$APP"
codesign --verify --deep --strict "$APP"
echo "构建完成: $APP"

if [ "$INSTALL" = 1 ]; then
  DEST="$HOME/Applications/UniOne.app"
  mkdir -p "$HOME/Applications"
  rm -rf "$DEST"
  cp -R "$APP" "$DEST"
  xattr -dr com.apple.quarantine "$DEST" 2>/dev/null || true   # 不设 quarantine
  echo "已安装: $DEST"
fi
