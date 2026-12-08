"""Amazon Quick 号每条回复的真实上游用量。

quickproxy 报给 Claude Code 的用量只是这一轮结束时的上下文（最后一步的输入，输出取各步之和）：上游一轮常走好几步，
原来各步全加，上下文被报成两倍，Claude Code 提前压缩。上游每一步、分段发送的回执、新开会话的探测、换号换会话的重试，
真实用量由 quickproxy 一轮一行写进号的 quickproxy 目录下的 usage-steps.jsonl（aws-quickwork-2api 的 usagelog.go 写明了格式）。
一行的 id 就是回复编号：CLIProxyAPI 把 quickproxy 的 chatcmpl-… 原样当成消息编号，Claude Code 记录里的 message.id 就是它，
所以按调用表（api_calls）里这个会话的回复编号和号就能一条条对上。

文件在查看器自己的数据目录里：自助加的号是 selfadd/<号>/quickproxy/，手工加的号是 aws/<号>/quickproxy/，
号的配置里写了 api.usage_log 就用它。是数据目录不是 Claude 那边的路径，所以用 pathlib。
只读不改；文件只会往后追加，记着读到哪儿，下次只读新增的部分，换了文件或变短了就从头再来；正在写的半行留到下次。
"""
import json
import threading
from pathlib import Path

_lock = threading.Lock()
_files: dict[str, dict] = {}   # 路径 → {"ino", "pos", "rows": {回复编号: 那一行}, "bad": 解析不了的行数}


def log_path(account: str) -> Path | None:
    """这个号的真实用量记录文件；不是 Amazon Quick 号就是 None"""
    from core import instance
    api = instance.API.get(account) or {}
    if api.get("usage_log"):
        return Path(api["usage_log"]).expanduser()
    if api.get("vendor") != "awsquick":
        return None
    for d in (instance.DATA / "selfadd" / account, instance.DATA / "aws" / account):
        if d.is_dir():
            return d / "quickproxy" / "usage-steps.jsonl"
    return instance.DATA / "selfadd" / account / "quickproxy" / "usage-steps.jsonl"


def load(p: Path) -> dict:
    """读到最新：{"rows": {回复编号: 行}, "bad": 解析不了的行数}"""
    st = p.stat()
    with _lock:
        f = _files.get(str(p))
        if f is None or f["ino"] != st.st_ino or st.st_size < f["pos"]:
            f = _files[str(p)] = {"ino": st.st_ino, "pos": 0, "rows": {}, "bad": 0}
        if st.st_size > f["pos"]:
            with open(p, "rb") as h:
                h.seek(f["pos"])
                data = h.read(st.st_size - f["pos"])
            end = data.rfind(b"\n") + 1
            for line in data[:end].splitlines():
                try:
                    r = json.loads(line)
                except ValueError:
                    f["bad"] += 1
                    continue
                if isinstance(r, dict) and r.get("id"):
                    f["rows"][r["id"]] = r
                else:
                    f["bad"] += 1
            f["pos"] += end
        return {"rows": f["rows"], "bad": f["bad"]}


def for_session(sid: str) -> dict:
    """这个会话里 Amazon Quick 号发的每条回复：{"replies": [{mid, account, upstream}], "notes": [说明]}。
    upstream 是 quickproxy 记的那一行（reported 报给 Claude Code 的、sum 全部加总、attempts 每次尝试每一步）；
    是 None 说明这条回复没有记录（转发程序换上会记用量的版本之前发的）。取不到的原因写进 notes，不当成「没有」"""
    from core import api_calls
    api_calls.INDEX.refresh()
    by_acct: dict[str, list[str]] = {}
    for mid, acc in api_calls.INDEX.accounts_of(sid).items():
        by_acct.setdefault(acc, []).append(mid)
    replies, notes = [], []
    for acc, mids in by_acct.items():
        p = log_path(acc)
        if p is None:
            continue
        if not p.exists():
            notes.append(f"{acc} 的真实用量记录 {p} 还不存在：转发程序还没换上会记用量的版本，或者换上以后这个号还没发过请求")
            continue
        try:
            got = load(p)
        except OSError as e:
            notes.append(f"{acc} 的真实用量记录读不了：{e}")
            continue
        if got["bad"]:
            notes.append(f"{acc} 的真实用量记录里有 {got['bad']} 行解析不了，已跳过")
        replies += [{"mid": m, "account": acc, "upstream": got["rows"].get(m)} for m in mids]
    return {"replies": replies, "notes": notes}
