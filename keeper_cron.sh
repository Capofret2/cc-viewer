#!/bin/bash
# 把开窗服务（keeper.py，见它开头的说明）装进当前用户的 crontab：每分钟用 flock 拉一次，已经在跑就直接退出，
# 机器重启后一分钟内自己起来。
# 用法：bash keeper_cron.sh [数据目录]
#   不给参数就照 core/instance.py 的规矩认（CC_VIEWER_DATA，不设时家目录的 .cc_viewer 里有 instance.json 就是它，否则是代码目录）；
#   查看器以别的系统用户运行、数据目录另放时，以那个用户的身份跑并给出数据目录：
#   bash keeper_cron.sh ~/.cc_viewer
# 用哪个 Python：环境变量 PYTHON 指定，不设就用 PATH 里的 python3（要装好 requirements.txt 里的依赖）。
# 装过的不重复装，装过旧写法的换成新的一行（按 keeper.py 和数据目录认）。卸掉：crontab -e 删掉那一行，再按数据目录 keeper_state.json 里的 pid 收掉它。
set -e
CODE=$(cd "$(dirname "$0")" && pwd)
if [ -n "${1:-}" ]; then DATA=$(cd "$1" && pwd); else DATA=$(cd "$CODE" && python3 -c 'from core import instance; print(instance.DATA)'); fi
[ -n "$DATA" ] && [ -d "$DATA" ] || { echo "认不出数据目录（$DATA）" >&2; exit 1; }
# 这个数据目录已经装过的那一行（没装过就是空的）
mine() { crontab -l 2>/dev/null | awk -v d="CC_VIEWER_DATA=$DATA " 'index($0, "keeper.py") && index($0, d)' || true; }
OLD=$(mine)
# 没指定 PYTHON 时沿用装过的那一行里的 Python（换写法重装时不悄悄换解释器），都没有才用 PATH 里的 python3
PY=${PYTHON:-$(printf '%s\n' "$OLD" | sed -n 's|.*\.keeper\.lock \([^ ]*\) keeper\.py.*|\1|p' | head -n 1)}
PY=${PY:-$(command -v python3)}
# TZ：系统时区可能不是 UTC+8（比如 America/Los_Angeles），cron 起的进程拿到的是系统时区，开窗服务要和查看器一样按 UTC+8 算
LINE="* * * * * cd $CODE && TZ=Asia/Shanghai CC_VIEWER_DATA=$DATA flock -n $DATA/.keeper.lock $PY keeper.py >> $DATA/keeper.log 2>&1"
if [ "$OLD" = "$LINE" ]; then
    echo "已经装过了：$OLD"
    exit 0
fi
# 装过旧写法的（比如没带 TZ）换成这一行，别的行原样留着
(crontab -l 2>/dev/null | awk -v d="CC_VIEWER_DATA=$DATA " '!(index($0, "keeper.py") && index($0, d))' || true; echo "$LINE") | crontab -
[ -z "$OLD" ] || echo "换掉了旧的：$OLD"
echo "装好了：$LINE"
echo "已经在跑的开窗服务还是旧环境：按 $DATA/keeper_state.json 里的 pid 收掉它，cron 一分钟内按这一行重新拉起"
