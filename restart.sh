#!/bin/bash
# 按端口重启一个自己起的查看器实例，以实例所属的系统用户运行。
# 归 systemd 管的实例要用 systemctl 重启：这个脚本另起的进程 systemd 不知道，它又会自己拉起一份，两份抢端口，
# 所以发现目标归 systemd 管就拒绝。
# 照旧进程原样重启：同一个 Python、同一个工作目录、同样的命令行参数、同一个数据目录（CC_VIEWER_DATA），
# 所以实例第一次要手动起，以后都靠它。网页对话里的 Claude 自己就是实例的子进程，要由它来重启时这样用：
#   setsid env -i HOME=$HOME USER=$USER LOGNAME=$USER PATH=/usr/bin:/bin \
#       bash -i -c '<代码目录>/restart.sh <端口> 0' </dev/null >/dev/null 2>&1 &
# setsid 让它脱离发起者（实例一关，发起它的 CLI 也会被收掉）；干净的环境加 bash -i 读 .bashrc，
# 和在终端里起的一样，不把 CLI 的环境变量带进新服务。要立刻重启就把等待秒数给 0。
# 先等给定的秒数，再预写存盘（见下面），再按进程号发 Ctrl+C 正常退出，等端口空出来，原样重新起。
# 日志记在实例数据目录的 restart.log，服务自己的输出接在同一目录的 nohup.out 后面。
# 要在停和起之间改数据目录里的文件，就设环境变量 BEFORE_START（一条 bash 命令），见下面。
# 日志按 UTC+8 记，不跟系统时区（系统时区可能是 America/Los_Angeles）
export TZ=Asia/Shanghai
PORT=${1:?用法：restart.sh <端口> [等待秒数，默认 60]}
DELAY=${2:-60}

pid=$(ss -ltnp | grep -o "127.0.0.1:$PORT .*pid=[0-9]*" | grep -o 'pid=[0-9]*' | cut -d= -f2 | head -1)
if [ -z "$pid" ]; then echo "$PORT 上没有自己的实例在跑，第一次要手动起" >&2; exit 1; fi
unit=$(grep -o '[^/]*\.service$' "/proc/$pid/cgroup")
if [ -n "$unit" ]; then
    # 用户服务的 cgroup 路径里有 user@；没有就是系统服务（比如挪进服务组 ccstack.slice 以后），用各自的重启脚本
    case "$(cat "/proc/$pid/cgroup")" in
        *user@*) echo "$PORT 的进程 $pid 归 systemd 的用户服务 $unit 管，不能用这个脚本重启，要用 systemctl --user restart ${unit%.service}" >&2 ;;
        *) echo "$PORT 的进程 $pid 归 systemd 的系统服务 $unit 管，不能用这个脚本重启，要用这个实例自己的重启脚本" >&2 ;;
    esac
    exit 1
fi
py=$(readlink "/proc/$pid/exe")
dir=$(readlink "/proc/$pid/cwd")
mapfile -d '' -t argv < "/proc/$pid/cmdline"
data=$(tr '\0' '\n' < "/proc/$pid/environ" | sed -n 's/^CC_VIEWER_DATA=//p')
# 旧进程没设 CC_VIEWER_DATA 时照 core/instance.py 的规矩认（家目录的 .cc_viewer 里有 instance.json 就是它，否则是代码目录），用旧进程的 HOME 去认
home=$(tr '\0' '\n' < "/proc/$pid/environ" | sed -n 's/^HOME=//p')
DATA=${data:-$(cd "$(dirname "$0")" && env -u CC_VIEWER_DATA HOME="${home:-$HOME}" "$py" -c 'from core import instance; print(instance.DATA)')}
[ -n "$DATA" ] && [ -d "$DATA" ] || { echo "认不出 $PORT 的数据目录（$DATA），没有重启" >&2; exit 1; }
LOG=$DATA/restart.log
say() { echo "$(date '+%F %T') $*" >> "$LOG"; }

say "计划 $DELAY 秒后重启 $PORT（进程 $pid：$py ${argv[*]:1}，工作目录 $dir，数据目录 $DATA）"
sleep "$DELAY"
# 记一笔现在热着多少会话（heat_report.py）：重启本身不让它们变冷，这次带着工具名单的改动才会，日志里留个数；算不出来也照样重启
(cd "$(dirname "$0")" && CC_VIEWER_DATA=$DATA timeout 20 "$py" heat_report.py) >> "$LOG" 2>&1 || say "（热着的会话这次没算出来，不影响重启）"
# 关旧服务之前先预写调用表和花费存盘（prewarm_cache.py），这期间旧服务照常服务；
# 存盘对得上时几秒就完，代码改过才从头读。预写出错就不重启（服务照旧是旧的），要跳过就设 NO_PREWARM=1
if [ -z "${NO_PREWARM:-}" ]; then
    say "先预写存盘"
    if ! (cd "$(dirname "$0")" && CC_VIEWER_DATA=$DATA timeout 1500 nice -n 10 "$py" prewarm_cache.py) >> "$LOG" 2>&1; then
        say "预写出错，没有重启 $PORT（上面是它的输出；确定要跳过预写就设 NO_PREWARM=1 再跑）"
        exit 1
    fi
fi
t_stop=$(date +%s.%N)   # 从这一刻到新服务的接口能回话，就是这次停了多久（最后记一笔）
if kill -0 "$pid" 2>/dev/null; then
    say "给旧服务 $pid 发 Ctrl+C"
    kill -INT "$pid"
    for _ in $(seq 1 150); do kill -0 "$pid" 2>/dev/null || break; sleep 0.2; done
    if kill -0 "$pid" 2>/dev/null; then say "30 秒还没退，发 SIGTERM"; kill -TERM "$pid"; sleep 3; fi
fi
say "旧服务退了：收尾 $(printf '%.1f' "$(echo "$(date +%s.%N) - $t_stop" | bc)") 秒"
for _ in $(seq 1 100); do ss -ltn | grep -q "127.0.0.1:$PORT " || break; sleep 0.2; done
# BEFORE_START：旧服务已退、新服务还没起的空档里要做的事（比如改数据目录里的 session_owners.json，
# 运行中的实例把这些表放在内存里，会整份写回、冲掉外面的改动）。失败只记日志，照样起服务
if [ -n "${BEFORE_START:-}" ]; then
    say "起之前先执行：$BEFORE_START"
    bash -c "$BEFORE_START" >> "$LOG" 2>&1 || say "上面这条执行失败（退出码 $?），照样起服务"
fi
cd "$dir" || { say "进不去原来的工作目录 $dir，没有重新起"; exit 1; }
[ -n "$data" ] && export CC_VIEWER_DATA=$data
nohup "$py" "${argv[@]:1}" >> "$DATA/nohup.out" 2>&1 &
say "新服务进程 $!"
# 等到接口真的回话（随便回个状态码就算，没登录是 401）：端口在听不说明能用了。最多等 180 秒
ready=""
for _ in $(seq 1 360); do
    code=$(curl -s --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 2 "http://127.0.0.1:$PORT/api/me" || true)
    if [ -n "$code" ] && [ "$code" != "000" ]; then ready=$(echo "$(date +%s.%N) - $t_stop" | bc); break; fi
    sleep 0.5
done
if [ -n "$ready" ]; then say "$PORT 已经起来了：从开始停到接口能回话 $(printf '%.1f' "$ready") 秒"; else say "$PORT 180 秒内接口没回话，看 $DATA/nohup.out"; fi
