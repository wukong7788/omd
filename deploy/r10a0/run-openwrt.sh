#!/bin/sh
set -eu
PATH="${PATH:+$PATH:}/usr/sbin:/usr/bin:/sbin:/bin"

job_dir="${1:-/mnt/data/us-sync-tool}"
case "$job_dir" in
    /*) ;;
    *) echo "Use an absolute job directory" >&2; exit 2 ;;
esac
[ -f "$job_dir/.env" ] || {
    echo "Missing .env in $job_dir" >&2
    exit 2
}

read_setting() {
    awk -v key="$1" 'index($0, key "=") == 1 { value = substr($0, length(key) + 2) }
        END { sub(/\r$/, "", value); print value }' "$job_dir/.env"
}

notify_failure() {
    notify_enabled=$(read_setting FEISHU_NOTIFY_ENABLED | tr -d '[:space:]')
    [ "$notify_enabled" != 0 ] || return 0
    webhook=$(read_setting FEISHU_WEBHOOK)
    if ! printf '%s\n' "$webhook" | grep -Eq '^https://open\.feishu\.cn/open-apis/bot/v2/hook/[A-Za-z0-9-]+$'; then
        echo 'OpenWrt failure notification unavailable: invalid Feishu webhook configuration' >&2
        return 1
    fi
    dataset=$(read_setting OMD_DATASET | tr -d '[:space:]' | tr '[:lower:]' '[:upper:]')
    [ -n "$dataset" ] || dataset='R10A0'
    title="OMD $dataset · OpenWrt 日线同步异常"
    stage='OpenWrt 同步任务'
    detail='同步进程异常退出，详见 OpenWrt 系统日志。'
    if grep -Fq "Price column 'close' contains NaN/null values" "$work/run.log"; then
        stage='Yahoo 日线校验'
        detail="Price column 'close' contains NaN/null values"
    elif grep -Eq 'OMD rejected .* bars|session coverage failed|Invalid XNYS snapshot date range' "$work/run.log"; then
        stage='Yahoo 日线采集或校验'
        detail='行情缺失、结构或交易日覆盖校验失败。'
    elif grep -Fq 'ahead of the local ready session' "$work/run.log"; then
        stage='OpenWrt 系统时钟校验'
        detail='R2 最新交易日晚于本地时间，请检查 OpenWrt 系统时钟。'
    elif grep -Eq 'R2 (copy|copyto|check|lsf|cat|latest)' "$work/run.log"; then
        stage='Cloudflare R2 读写或发布校验'
        detail='R2 操作失败，请查看 OpenWrt 系统日志。'
    elif grep -Eq 'Feishu (failed|rejected|delivery|response)' "$work/run.log"; then
        stage='OpenWrt 飞书成功通知'
        detail='行情同步已完成，本次成功卡片发送失败。'
    elif grep -Fq 'OpenWrt state directory is missing' "$work/run.log"; then
        stage='OpenWrt 本地配置'
        detail='同步状态目录不存在。'
    elif [ "$1" -eq 125 ] || [ "$1" -eq 126 ] || [ "$1" -eq 127 ]; then
        stage='OpenWrt Docker 启动'
        detail='同步容器未能正常启动。'
    fi

    # Both the config and payload are passed on stdin or through a private temp file.
    # A host-side request also works when Docker fails to start.
    NOTIFY_TITLE=$title NOTIFY_STAGE=$stage NOTIFY_DETAIL=$detail NOTIFY_EXIT=$1 \
        NOTIFY_AT=$(date -u '+%Y-%m-%d %H:%M:%S') NOTIFY_EPOCH=$(date +%s) \
        NOTIFY_SIGNING_SECRET=$(read_setting FEISHU_SECRET) ucode -e '
        let message = {
            msg_type: "interactive",
            card: {
                schema: "2.0",
                header: {template: "red", title: {tag: "plain_text", content: getenv("NOTIFY_TITLE")}},
                body: {elements: [{tag: "markdown", content: sprintf(
                    "**阶段** %s\n**报错** %s\n**OpenWrt 退出码** %s\n**发生时间（UTC）** %s",
                    getenv("NOTIFY_STAGE"), getenv("NOTIFY_DETAIL"), getenv("NOTIFY_EXIT"), getenv("NOTIFY_AT")
                )}]}
            }
        };
        let secret = getenv("NOTIFY_SIGNING_SECRET");
        if (secret) {
            let sha256 = require("digest").sha256;
            function unhex(hex) {
                let bytes = "";
                for (let i = 0; i < length(hex); i += 2)
                    bytes += chr(int(substr(hex, i, 2), 16));
                return bytes;
            }
            let timestamp = getenv("NOTIFY_EPOCH");
            let key = timestamp + "\n" + secret;
            if (length(key) > 64)
                key = unhex(sha256(key));
            let inner = "", outer = "";
            for (let i = 0; i < 64; i++) {
                let byte = i < length(key) ? ord(key, i) : 0;
                inner += chr(byte ^ 0x36);
                outer += chr(byte ^ 0x5c);
            }
            message.timestamp = timestamp;
            message.sign = b64enc(unhex(sha256(outer + unhex(sha256(inner)))));
        }
        print(sprintf("%J", message));
    ' >"$work/card.json" || return 1
    if ! printf 'url = "%s"\n' "$webhook" | curl --config - \
        --silent --fail --connect-timeout 8 --max-time 20 \
        --header 'Content-Type: application/json; charset=utf-8' \
        --data-binary "@$work/card.json" --output "$work/reply.json"; then
        echo 'OpenWrt failure notification could not reach Feishu' >&2
        return 1
    fi
    code=$(jsonfilter -i "$work/reply.json" -e '@.code' 2>/dev/null || true)
    [ -n "$code" ] || code=$(jsonfilter -i "$work/reply.json" -e '@.StatusCode' 2>/dev/null || true)
    if [ "$code" != 0 ]; then
        echo 'OpenWrt failure notification was not accepted by Feishu' >&2
        return 1
    fi
    echo 'Feishu accepted OpenWrt failure notification'
}

umask 077
work=$(mktemp -d "$job_dir/.run.XXXXXX")
trap 'rm -rf "$work"' EXIT HUP INT TERM

if [ ! -d "$job_dir/state" ]; then
    echo 'OpenWrt state directory is missing' >"$work/run.log"
    status=2
elif docker run --rm --read-only \
    --cap-drop ALL --security-opt no-new-privileges \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777 \
    --env-file "$job_dir/.env" \
    --mount "type=bind,source=$job_dir/state,target=/state" \
    us-sync-tool:local >"$work/run.log" 2>&1; then
    status=0
else
    status=$?
fi

cat "$work/run.log"
if [ "$status" -ne 0 ]; then
    notify_failure "$status" || echo 'OpenWrt failure notification did not complete' >&2
fi
exit "$status"
