#!/bin/zsh
# 登录后用「终端」自动打开 start-hub.command。
#   安装：zsh tools/autostart/install.sh
#   卸载：zsh tools/autostart/install.sh --uninstall
# launchd 只负责「登录时打开终端」，不直接运行代发，所以不需要新的系统权限。
set -e
LABEL="com.wechat-ai-hub.autostart"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
SCRIPT="${0:A:h}/start-hub.command"

if [[ "$1" == "--uninstall" ]]; then
  launchctl bootout "gui/$UID/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  echo "已移除开机自启：$PLIST"
  exit 0
fi

chmod +x "$SCRIPT"
mkdir -p "${PLIST:h}"
cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/open</string>
    <string>-a</string>
    <string>Terminal</string>
    <string>$SCRIPT</string>
  </array>
  <key>RunAtLoad</key><true/>
</dict>
</plist>
EOF
plutil -lint "$PLIST" >/dev/null
echo "已安装开机自启：$PLIST"
echo "下次登录时会自动打开终端运行 $SCRIPT"
