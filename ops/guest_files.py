"""运行 Claude 的那个用户（instance.RUN_AS）要直接运行或读取的代码目录文件，以及以它的身份查一遍权限还在不在、由代码目录的主人照清单补齐。

代码目录对别的用户不可读时，这些文件要按 ACL 单独放行。放行原来挂在文件上，
改文件的工具要是写一份新文件再换掉旧的，新文件只带目录的默认 ACL，放行就没了：比如 claude_via_bashrc.sh 改完丢了放行，
RUN_AS 执行不了它，所有会话都拉不起 CLI，只报「退出码 1」。
所以可以按权限分目录（另有切换工具）：真文件放进 guest/（只给代码目录上具名放行的用户）、pub/（再加上所有人），
放行挂在目录的默认 ACL 上，整份换掉的新文件自动带上；根目录原来的名字留软链接，所有调用点、提示词里的路径都不用改。
没切换的部署（开源版、切换之前）照旧按文件查。

查：实例启动时（server.py）、重启之前各一次；以代码目录的主人运行的实例每分钟照清单补一次（ops/routes.py「权限自检」）。
单独运行：CC_VIEWER_DATA=<数据目录> python3 guest_files.py，有问题退出码 1；加 --fix 由代码目录的主人照清单补齐（只加不减，跑几次都一样）。"""
import os
import pwd
import re
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

from core import instance

CODE = Path(__file__).resolve().parent.parent
# 文件 → 要的权限（r 读、x 运行）。都是 Claude 那边直接用到的：拉起 CLI 的启动脚本、hostfs 的读写小助手、
# 集中登录的 apiKeyHelper、人设卡钩子，以及会话里会敲的 ccssh、ccpersona、ccname、ccmodel、cctodo、cceat、ccchan、ccsub、ccgroup、ccrecall、ccrun、ccagent 和实验脚本导入的包装 SDK
NEED = {
    "ccagent": "rx",
    "ccsub": "rx",
    "ccgroup": "rx",
    "claude_via_bashrc.sh": "rx",
    "hostfs_helper.py": "r",
    "ops/agy_worker.py": "r",   # 原生执行/文件助手只读代码，不开放查看器数据
    "ops/agy_plan_probe.py": "r",   # 以执行身份读 agy 启动横幅上的套餐（convo/antigravity.py 的 plan_fetch）
    "cc_auth_helper.py": "r",
    "persona_hook": "rx",
    "ccssh": "rx",
    "ccpersona": "rx",
    "ccname": "rx",
    "ccmodel": "rx",
    "cctodo": "rx",
    "cctimer": "rx",  # agy 持久定时任务入口，经内核认会话身份
    "ccmem": "rx",      # 查看器代管的记忆（convo/memory.py），会话里的 AI 用它读写
    "cceat": "rx",      # 吃什么（tools/eat.py），用户敲 /吃什么 时会话里的 AI 用它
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
# 可选的文件：有的部署里没有（开源版没有 WORKFLOWS.md、cceat），文件不存在就不查
OPTIONAL = {"WORKFLOWS.md", "cceat"}

# 独立环境的会话以各人自己的系统用户运行，只放行 RUN_AS 不够：下面这几个还要对所有人开放（other 位）。
# 前四个是一开始就定要开放的；ccagent 往下那几个原来就对所有人开着（靠文件的 other 位，没写进清单），照原样保留
OTHERS = {
    "ccssh": "rx",
    "ccpersona": "rx",
    "persona_hook": "rx",
    "cc_auth_helper.py": "r",
    "ccagent": "rx",
    "ccsub": "rx",
    "ccgroup": "rx",
    "ccname": "rx",
    "ccmodel": "rx",
    "ccchan": "rx",
    "ccqun": "rx",
    "ccrecall": "rx",
}

# 按权限分的目录 → 对所有人的放行（目录本身只给进入，里面新建的文件按这个默认放行）
DIRS = {"guest": "", "pub": "rx"}
# 已经是目录、上面挂着默认放行的，原地不挪
STAY = {"sdk_client"}
# 根目录的名字 → 真文件挪去的目录：要对所有人开放的进 pub/，其余进 guest/
LAYOUT = {name: ("pub" if name in OTHERS else "guest") for name in NEED if "/" not in name and name not in STAY}
# 另外要的软链接：ccagent 在自己旁边找 WORKFLOWS.md（按真实路径），它在 pub/、说明在 guest/
EXTRA_LINKS = {"pub/WORKFLOWS.md": "../guest/WORKFLOWS.md"}


def switched() -> bool:
    """切换过了没有（guest/、pub/ 在不在）"""
    return any((CODE / d).is_dir() for d in DIRS)


def owner() -> bool:
    """当前用户是不是代码目录的主人（只有主人能 setfacl）"""
    return CODE.stat().st_uid == os.getuid()


def getfacl(paths) -> dict[str, dict[str, str]]:
    """一次读好几个路径的 ACL（软链接读它指向的真文件，传进来的最好已经是真路径）：路径 → {"user:<用户>": "r-x", "other:": "---", "mask:": "rwx", "default:user:<用户>": …}。
    读不到哪个就报错，「读不到」不能当成「没放行」去补，也不能当成「放行了」"""
    paths = [str(p) for p in paths]
    p = subprocess.run(["getfacl", "-p", "-E", "--", *paths], stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=20)
    out, cur = {}, None
    for raw in p.stdout.splitlines():
        # getfacl 把空格、非 ASCII 这些字节写成 \八进制，路径要还原了才对得上
        line = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m.group(1), 8)]), raw).decode(errors="replace")
        if line.startswith("# file: "):
            cur = out.setdefault(line[len("# file: "):], {})
        elif line and not line.startswith("#") and cur is not None:
            tag, _, perm = line.rpartition(":")
            cur[tag] = perm
    missing = [x for x in paths if x not in out]
    if missing:
        err = p.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"getfacl 读不到 {'、'.join(missing)}（{err or f'退出码 {p.returncode}'}）")
    return out


def granted_users() -> list[str]:
    """代码目录上具名放行的用户（比如 RUN_AS 和查看器自己的用户）：清单里的文件都要给他们。不写死用户名，换了部署照目录上的认"""
    acl = getfacl([CODE])[str(CODE)]
    return sorted(t.split(":", 1)[1] for t in acl if t.startswith("user:") and t != "user:")


def _has(perm: str, need: str) -> bool:
    return all(f in perm for f in need)


def _union(perm: str, need: str) -> str:
    return "".join(f for f in "rwx" if f in perm or f in need)


def plan() -> list[tuple[Path, str, str]]:
    """照清单比对现在的 ACL，返回要补的：(真路径, setfacl -m 的那一项, 中文说明)。只读，不改。
    只加不减：清单要的权限缺了才补，已有的多出来的不动。具名项被掩码挡住时也重设一遍，setfacl 会照所有具名项重算掩码"""
    users = granted_users()
    want: list[tuple[Path, str, str, str, str]] = []   # (路径, 给具名用户的, 给所有人的, 默认给具名用户的, 默认给所有人的)
    for name, need in NEED.items():
        path = CODE / name
        if name in OPTIONAL and not path.exists():
            continue
        dflt = need if path.is_dir() else ""
        want.append((path.resolve(), need, OTHERS.get(name, ""), dflt, ""))
    for d, other in DIRS.items():
        path = CODE / d
        if path.is_dir():
            want.append((path, "rx", "x" if other else "", "rx", other))
    acls = getfacl([w[0] for w in want])
    out = []
    for path, need_u, need_o, dflt_u, dflt_o in want:
        acl = acls[str(path)]
        for pre, nu, no in (("", need_u, need_o), ("default:", dflt_u, dflt_o)):
            short = "d:" if pre else ""
            what = "默认" if pre else ""
            mask = acl.get(f"{pre}mask:", "rwx")
            for u in users if nu else ():
                have = acl.get(f"{pre}user:{u}", "")
                if not _has(have, nu) or not _has(mask, nu):
                    why = f"{what}没给 {u}" if not have else (f"{what}给 {u} 的是 {have}" if not _has(have, nu) else f"{what}掩码 {mask} 挡住了 {u}")
                    out.append((path, f"{short}u:{u}:{_union(have, nu)}", f"{path}：{why}，要 {nu}"))
            if no:
                have = acl.get(f"{pre}other:", "")
                if not _has(have, no):
                    out.append((path, f"{short}o::{_union(have, no)}", f"{path}：{what}其他用户是 {have or '无'}，要 {no}"))
    return out


def fix() -> list[str]:
    """由代码目录的主人照清单补齐（plan 里的每一项 setfacl -m），返回做了什么（中文，一项一行）；没缺的什么都不做。不是主人就报错"""
    if not owner():
        raise PermissionError(f"只有代码目录 {CODE} 的主人能补权限")
    done = []
    by_path: dict[Path, list[tuple[str, str]]] = {}
    for path, spec, why in plan():
        by_path.setdefault(path, []).append((spec, why))
    for path, items in by_path.items():
        p = subprocess.run(["setfacl", "-m", ",".join(s for s, _ in items), "--", str(path)],
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        if p.returncode != 0:
            raise RuntimeError(f"setfacl {path} 失败（{p.stderr.strip() or f'退出码 {p.returncode}'}）")
        done += [f"补上了：{why}" for _, why in items]
    return done


def layout_problems() -> list[str]:
    """切换过以后：根目录原来的名字都要是指向 guest/、pub/ 里真文件的软链接。有人把软链接换成了普通文件（比如绕开 Edit 直接写），
    那份就又没有目录的默认放行了；这里只报，不自己挪（挪文件是切换工具的事）"""
    if not switched():
        return []
    out = []
    for name, d in LAYOUT.items():
        p, target = CODE / name, f"{d}/{name}"
        if name in OPTIONAL and not os.path.lexists(p):
            continue
        if not p.is_symlink():
            out.append(f"{p} 应该是指向 {target} 的软链接，现在{'是普通文件' if p.exists() else '不在'}（真文件放在 {d}/ 里才带得上目录的默认放行）")
        elif os.readlink(p) != target:
            out.append(f"{p} 指向 {os.readlink(p)}，应该指向 {target}")
        elif not p.exists():
            out.append(f"{p} 指向的 {target} 不在")
    for link, target in EXTRA_LINKS.items():
        p = CODE / link
        if (CODE / link.split("/")[0]).is_dir() and not (p.is_symlink() and os.readlink(p) == target and p.exists()):
            out.append(f"{p} 应该是指向 {target} 的软链接")
    return out


def others_problems() -> list[str]:
    """直接看 OTHERS 里每个文件的 other 位（ACL 的 other 项就是它），以及代码目录给不给别人进入；不用 sudo。"""
    bits = {"r": stat.S_IROTH, "x": stat.S_IXOTH}
    out = []
    dirs = [CODE] + [CODE / "pub"] * (CODE / "pub").is_dir()
    for d in dirs:
        if not d.stat().st_mode & stat.S_IXOTH:
            out.append(f"其他用户（独立环境）不能进入 {d}")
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
    """以 RUN_AS 的身份查 NEED 里每个文件，返回缺了的权限（中文说明）；查看器和 Claude 是同一个用户时不用 sudo，改成照清单比对 ACL。
    几种情况都带上 others_problems()、layout_problems() 查出的。
    sudo 本身用不了也算一条问题，「查不了」不能当成「没问题」。"""
    me = pwd.getpwuid(os.getuid()).pw_name
    user = instance.RUN_AS
    head = layout_problems() + others_problems()
    if not user or user == me:
        # 没装 acl 工具的部署（开源版多半是）也就没有具名放行可查；其他用户那几条 others_problems 已经按 other 位查过，这里不重复
        if not shutil.which("getfacl"):
            return head
        try:
            return head + [why for _, spec, why in plan() if not spec.startswith("o::")]
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
            return head + [f"没能照清单比对 ACL（{type(e).__name__}: {e}）"]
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
        return head + [f"没能以 {user} 的身份检查（{type(e).__name__}: {e}）"]
    if p.returncode != 0:
        return head + [f"没能以 {user} 的身份检查（sudo 退出码 {p.returncode}：{p.stderr.strip()}）"]
    out = []
    for i in p.stdout.split():
        flag, path, what = checks[int(i)]
        out.append(f"{user} 不能{what} {path}")
    return head + out


if __name__ == "__main__":
    if "--fix" in sys.argv[1:]:
        try:
            for line in fix():
                print(line)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
            print(f"没补成：{type(e).__name__}: {e}")
            sys.exit(1)
    bad = problems()
    for line in bad:
        print(line)
    if bad:
        print(f"补法：由代码目录的主人运行 python3 guest_files.py --fix（照清单补齐，只加不减）；手动补是 setfacl -m u:<用户>:rx <真文件>（只读的用 r）")
        print("其他用户那几条：setfacl -m o::rx <真文件>（只读的用 o::r）；软链接被换成普通文件的，由代码目录的主人用权限分目录的切换工具重新切换一次")
    sys.exit(1 if bad else 0)
