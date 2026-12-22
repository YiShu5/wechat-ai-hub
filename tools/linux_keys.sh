#!/bin/bash
# 从正在运行的 Linux 微信容器提取测试账号的数据库密钥，存到 tickets/linux/keys.json（不进 Git）。
# 需要容器带 --cap-add SYS_PTRACE，且测试账号已登录。只打印结果，不打印密钥。
set -euo pipefail
cd "$(dirname "$0")/.."
PATH="$HOME/.local/share/wx-docker/bin:$PATH"
name="${1:-weixin-runtime}"
home=/var/lib/wx-home   # 放在容器内部；与 Mac 共享的 /config 不支持 Unix socket

docker exec -u 0 "$name" sh -ec "mkdir -p $home && chmod 700 $home && ln -sfn /config/xwechat_files $home/xwechat_files"
docker exec -u 0 -e HOME=$home "$name" wx init >/dev/null 2>&1 || {
    echo "提取失败：请确认测试账号已登录，且容器带有 SYS_PTRACE 权限" >&2
    exit 1
}
mkdir -p tickets/linux
umask 077
tmp=$(mktemp tickets/linux/keys.XXXXXX)
trap 'rm -f "$tmp"' EXIT
docker exec -u 0 "$name" cat $home/.wx-cli/all_keys.json > "$tmp"
count=$(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1]))))' "$tmp")
mv "$tmp" tickets/linux/keys.json
echo "已保存 $count 个数据库密钥到 tickets/linux/keys.json"
