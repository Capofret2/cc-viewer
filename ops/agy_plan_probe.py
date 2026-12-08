"""以执行身份在 tmux 里起一次 agy 交互模式，读取启动横幅上的套餐等级，读到即退出。

agy 没有专门查套餐的命令：-p 的 /usage、/credits 只给额度和余额，套餐只写在交互模式启动横幅的账号标识后面，
形如「(Google AI Pro)」，启动后数秒才补上。
新号第一次进交互模式需先过几页首次引导：配色选默认项；服务条款和数据使用页把默认勾上的
「同意 Google 收集交互数据」取消，确认屏幕上是未勾选状态再点 Done；信任工作目录页选信任
（工作目录是查额度专用的空目录 quota-work）。认不出的页面一律不按、报错退出，不替号主做别的选择。
从头到尾只按方向键和回车，不输入任何文字。

由 convo/antigravity.py 的 plan_fetch 经 ops/agy_worker.py exec 以执行身份调用（工作目录已经进了 quota-work），
只用标准库、不导入查看器代码。参数：agy 程序路径。stdout 最后一行是 JSON：
{"ok": true, "plan": "Google AI Pro", "pages": [过了哪几页引导]}，或 {"ok": false, "error": 代号, "screen": [最后一屏，邮箱换成 <邮箱>], "pages": [...]}。
"""
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid

LIMIT = 75   # 整个检测最多多久；plan_fetch 等子进程比它长，留出收尾的时间
SOCK = f"agyplan-{os.getpid()}-{uuid.uuid4().hex[:6]}"   # 每次单开一个 tmux 服务，收的时候整个关掉，不碰别人的 tmux
EMAIL = re.compile(r"[^\s@()<>]+@[^\s@()<>]+\.[A-Za-z]{2,}")
PLAN = re.compile(r"[^\s@()<>]+@[^\s@()<>]+\.[A-Za-z]{2,}\s+\(([^()]{2,60})\)")
CHECKED = re.compile(r"\[\s*[xX✓✔*●■]\s*\]|☑|☒|◉")
UNCHECKED = re.compile(r"\[\s\]|☐|○|◯")
SGR = re.compile(r"\x1b\[[0-9;:]*m")
MARK = re.compile(r"^\s*[>❯›▶➜→]")
LAST = [""]   # 最后一次抓到的屏幕（不带样式），出错时带回去
PANE = [None]
PAGES = []    # 这次过了哪几页引导（按先后），和结果一起带回去写日志


class Stop(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def tmux(*args):
    return subprocess.run(["tmux", "-L", SOCK, "-f", "/dev/null", *args], capture_output=True, text=True, timeout=10)


def screen(esc=False):
    r = tmux("capture-pane", "-p", *(["-e"] if esc else []), "-t", "t")
    if r.returncode:
        raise Stop("agy_exited")   # 会话没了：agy 自己退出了
    LAST[0] = SGR.sub("", r.stdout)
    return r.stdout


def press(key):
    tmux("send-keys", "-t", "t", key)
    time.sleep(0.8)


def page(s):
    if "Select login method" in s or "not signed in" in s:
        return "login"
    if "Choose your color scheme" in s:
        return "color"
    if "Terms of Service" in s and "Data Use" in s:
        return "tos"
    if "Yes, I trust this folder" in s:
        return "trust"
    if PLAN.search(s):
        return "plan"
    return None


def agreed(s):
    """数据使用那一项此刻勾没勾上；认不出来就停下，不猜。"""
    line = next((l for l in s.splitlines() if "Yes, I agree" in l), None)
    if line is None:
        raise Stop("tos_unknown")
    head = line.split("Yes, I agree")[0]
    if CHECKED.search(head):
        return True
    if UNCHECKED.search(head):
        return False
    raise Stop("tos_unknown")


def sig(raw, word):
    """按钮那一行里这个按钮自己那一截（按空格切开，连着样式码），前面紧挨着的焦点记号（「>」之类，或者只有样式码的一截）也算上：
    焦点移到它上面时这一截会变（反显、加记号），别的按钮那一截不变，用来认焦点在哪个按钮上。不能截一段固定宽度：会把隔壁按钮的高亮也截进来"""
    for line in raw.splitlines():
        plain = SGR.sub("", line)
        if "Previous" in plain and "Done" in plain:
            parts = line.split(" ")
            for i, part in enumerate(parts):
                if word in SGR.sub("", part):
                    prev = parts[i - 1] if i else ""
                    lead = prev if SGR.sub("", prev).strip() in ("", ">", "❯", "›", "▶", "➜", "→") else ""
                    return lead + "|" + part
    return None


def color():
    press("Enter")   # 光标默认停在第一项（terminal），只按回车，不挑别的


def tos():
    if agreed(SGR.sub("", screen())):
        press("Enter")   # 这一页回车是切换那个勾
        if agreed(SGR.sub("", screen())):
            raise Stop("tos_toggle")
    raw = screen(True)
    base = {w: sig(raw, w) for w in ("Previous", "Done")}
    if None in base.values():
        raise Stop("tos_unknown")
    # 焦点从勾选那一项往下移到按钮上；落到「Previous」就再往右。每按一次都核对勾还是没勾的，焦点认准在 Done 上才按回车
    for key in ("Down", "Down", "Right", "Tab", "Down"):
        press(key)
        raw = screen(True)
        plain = SGR.sub("", raw)
        if page(plain) != "tos":
            raise Stop("tos_left")
        if agreed(plain):
            raise Stop("tos_toggle")
        on = [w for w in base if sig(raw, w) != base[w]]
        if on == ["Done"]:
            press("Enter")
            if page(SGR.sub("", screen())) == "tos":
                raise Stop("tos_stuck")
            return
    raise Stop("tos_nav")


def trust():
    for _ in range(3):
        s = SGR.sub("", screen())
        yes = next((l for l in s.splitlines() if "Yes, I trust this folder" in l), None)
        no = next((l for l in s.splitlines() if "No, exit" in l), None)
        if yes is None or no is None:
            raise Stop("trust_unknown")
        if MARK.match(yes) and not MARK.match(no):
            press("Enter")
            return
        if MARK.match(no) and not MARK.match(yes):
            press("Up")
            continue
        raise Stop("trust_unknown")
    raise Stop("trust_unknown")


STEPS = {"color": color, "tos": tos, "trust": trust}


def run(cli):
    os.environ["TERM"] = "xterm-256color"   # tmux 服务和里面的 agy 照这个环境起；查额度那套环境里是 dumb、NO_COLOR
    os.environ.pop("NO_COLOR", None)
    cmd = "exec env TERM=xterm-256color " + shlex.quote(cli)
    r = tmux("new-session", "-d", "-s", "t", "-x", "160", "-y", "48", "-c", os.getcwd(), cmd)
    if r.returncode:
        raise Stop("tmux_failed")
    with_pid = tmux("display-message", "-p", "-t", "t", "#{pane_pid}").stdout.strip()
    PANE[0] = int(with_pid) if with_pid.isdigit() else None
    end, seen = time.monotonic() + LIMIT, {}
    while time.monotonic() < end:
        time.sleep(1)
        s = SGR.sub("", screen())
        p = page(s)
        if p == "plan":
            return PLAN.search(s).group(1).strip()
        if p == "login":
            raise Stop("not_signed_in")
        if p in STEPS:
            seen[p] = seen.get(p, 0) + 1
            if seen[p] > 2:
                raise Stop(p + "_loop")
            PAGES.append(p)
            STEPS[p]()
    raise Stop("timeout")


def cleanup():
    tmux("kill-server")
    pid = PANE[0]
    for _ in range(30):
        try:
            os.kill(pid, 0) if pid else None
        except ProcessLookupError:
            break
        if not pid:
            break
        time.sleep(0.1)
    else:
        try:
            os.killpg(pid, signal.SIGKILL)   # 关了 tmux 三秒还在：整组收掉
        except (ProcessLookupError, PermissionError):
            pass
    path = os.path.join(os.environ.get("TMUX_TMPDIR") or "/tmp", f"tmux-{os.getuid()}", SOCK)
    if os.path.exists(path):
        os.unlink(path)


def tail():
    lines = [EMAIL.sub("<邮箱>", l.rstrip())[:160] for l in LAST[0].splitlines() if l.strip()]
    return lines[-40:]


if __name__ == "__main__":
    try:
        out = {"ok": True, "plan": run(sys.argv[1])}
    except Stop as e:
        out = {"ok": False, "error": e.code, "screen": tail()}
    except Exception as e:
        out = {"ok": False, "error": "crash", "detail": type(e).__name__, "screen": tail()}
    finally:
        cleanup()
    out["pages"] = PAGES
    print(json.dumps(out, ensure_ascii=False), flush=True)
