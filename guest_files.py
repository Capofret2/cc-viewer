"""运行 Claude 的那个用户（instance.RUN_AS）要直接运行或读取的代码目录文件，以及以它的身份查一遍权限还在不在。

代码目录对别的用户不可读时，这些文件要按 ACL 单独放行。放行挂在文件上，
改文件的工具要是写一份新文件再换掉旧的，新文件只带目录的默认 ACL，放行就没了：比如 claude_via_bashrc.sh 改完丢了放行，
RUN_AS 执行不了它，所有会话都拉不起 CLI，只报「退出码 1」。
所以实例启动时（server.py）查一遍，重启脚本里也可以先跑一次。
单独运行：CC_VIEWER_DATA=<数据目录> python3 guest_files.py，有问题退出码 1。"""
import os
import pwd
import shlex
import stat
import subprocess
import sys
from pathlib import Path

import instance

CODE = Path(__file__).resolve().parent
# 文件 → 要的权限（r 读、x 运行）。都是 Claude 那边直接用到的：拉起 CLI 的启动脚本、hostfs 的读写小助手、
# 集中登录的 apiKeyHelper、人设卡钩子，以及会话里会敲的 ccssh、ccpersona、ccname、cctodo、ccchan、ccsub、ccgroup、ccrecall、ccrun、ccagent 和实验脚本导入的包装 SDK
NEED = {
    "ccagent": "rx",
    "ccsub": "rx",
    "ccgroup": "rx",
    "claude_via_bashrc.sh": "rx",
    "hostfs_helper.py": "r",
    "cc_auth_helper.py": "r",
    "persona_hook": "rx",
    "ccssh": "rx",
    "ccpersona": "rx",
    "ccname": "rx",
    "cctodo": "rx",
    "ccchan": "rx",
    "ccqun": "rx",      # 群聊会话压缩后带回记录的钩子（groupchat.py）
    "ccrecall": "rx",
    "ccrun": "rx",
    "WORKFLOWS.md": "r",   # SDK、ccrun、ccagent 的用法说明：ccagent 的帮助叫人去读它
    # 包装 SDK（实验脚本 import ccviewer_sdk）：目录上设了 RUN_AS 的默认权限，新文件会带上，改写过的文件照样要查
    "sdk_client": "rx",
    "sdk_client/ccviewer_sdk": "rx",
    "sdk_client/ccviewer_sdk/__init__.py": "r",
    "sdk_client/ccviewer_sdk/_client.py": "r",
    # 会话记录备份：运行 Claude 的用户的 crontab 每 10 分钟以 python3 -I 跑它，读不到就停了备份、只在它的 archive.log 里报错
    "archive_transcripts.py": "r",
}
# 可选的说明文件：有的部署里没有（开源版没有 WORKFLOWS.md），文件不存在就不查
OPTIONAL = {"WORKFLOWS.md"}

# 独立环境的会话以各人自己的系统用户运行，只放行 RUN_AS 不够：下面这几个还要对所有人开放（other 位）。
# 放行挂在文件上，文件被整份换掉时 other 位跟着丢，独立环境就连门卫都用不了，所以也要查
OTHERS = {
    "ccssh": "rx",
    "ccpersona": "rx",
    "persona_hook": "rx",
    "cc_auth_helper.py": "r",
}


def others_problems() -> list[str]:
    """直接看 OTHERS 里每个文件的 other 位（ACL 的 other 项就是它），以及代码目录给不给别人进入；不用 sudo。"""
    bits = {"r": stat.S_IROTH, "x": stat.S_IXOTH}
    out = []
    if not CODE.stat().st_mode & stat.S_IXOTH:
        out.append(f"其他用户（独立环境）不能进入代码目录 {CODE}")
    for name, need in OTHERS.items():
        path = CODE / name
        try:
            mode = path.stat().st_mode
        except OSError as e:
            out.append(f"查不了 {path}（{type(e).__name__}: {e}）")
            continue
        for flag in need:
            if not mode & bits[flag]:
                what = "读" if flag == "r" else "运行"
                out.append(f"其他用户（独立环境）不能{what} {path}")
    return out


def problems() -> list[str]:
    """以 RUN_AS 的身份查 NEED 里每个文件，返回缺了的权限（中文说明）；查看器和 Claude 是同一个用户时这部分不用查。
    两种情况都带上 others_problems() 查出的。
    sudo 本身用不了也算一条问题，「查不了」不能当成「没问题」。"""
    me = pwd.getpwuid(os.getuid()).pw_name
    user = instance.RUN_AS
    if not user or user == me:
        return others_problems()
    checks = [("x", CODE, "进入代码目录")]
    for name, need in NEED.items():
        if name in OPTIONAL and not (CODE / name).exists():
            continue
        for flag in need:
            checks.append((flag, CODE / name, "读" if flag == "r" else "运行"))
    # 一次 sudo 查完：每一项没过就打印它的序号
    script = "; ".join(f"[ -{flag} {shlex.quote(str(path))} ] || echo {i}" for i, (flag, path, _) in enumerate(checks))
    try:
        p = subprocess.run(["sudo", "-n", "-u", user, "--", "/bin/sh", "-c", script],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        return [f"没能以 {user} 的身份检查（{type(e).__name__}: {e}）"]
    if p.returncode != 0:
        return [f"没能以 {user} 的身份检查（sudo 退出码 {p.returncode}：{p.stderr.strip()}）"]
    out = []
    for i in p.stdout.split():
        flag, path, what = checks[int(i)]
        out.append(f"{user} 不能{what} {path}")
    return others_problems() + out


if __name__ == "__main__":
    bad = problems()
    for line in bad:
        print(line)
    if bad:
        print(f"补法：setfacl -m u:{instance.RUN_AS}:rx <文件>（只读的用 r），由代码目录的主人执行")
        print("其他用户那几条的补法：setfacl -m o::rx <文件>（只读的用 o::r），由代码目录的主人执行")
    sys.exit(1 if bad else 0)
