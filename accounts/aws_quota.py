"""Amazon Quick（vendor 是 awsquick 的号）的额度：本月额度和滚动的会话额度，不是 Claude 的 5 小时、本周窗口。

来源是这个号自己的 quickproxy 新加的 GET /v1/quota（aws-quickwork-2api 的 internal/proxy/usage.go）：quickproxy 用账号库里现有的令牌
（快过期时按它原来的刷新机制刷新），问 user-info（登录、刷新令牌后取身份信息的同一个接口）回包里的 usageSummary，只交出额度字段。
凭据一直只在 quickproxy 进程里：查看器手里只有 quickproxy 自己配置里的本地钥匙（api_keys），不读账号库、不碰令牌，也不另开导出凭据的口子。

quickproxy 的配置按这个顺序找，用第一个存在的：号配置里写的 api.<号>.quickproxy_config；自助加号的 selfadd/<号>/quickproxy/config.json；
手工加号的数据目录 aws/<号>/quickproxy/config.json。都找不到就报查看器读不到，不当成没有额度
（跨系统用户部署时需确保运行查看器的系统用户有权读取该配置文件）。

结果和别的 API 号的余额存在同一处（usage_probe.save_balance → balance/<号>.json），kind 写 awsquick，前端 quota.js 的 awsCell 认它：
{kind, entitlement, plan, overage, month: {used, available, provisioned, resets_at}, session: {used, resume_min}, checked_at}。
接口没给的项是 None，前端写「–」，不当成满额。resume_min 是查询那一刻起还要等几分钟，不是固定的重置时刻。
查不到时不拿旧值顶，也不把旧读数冒充成新的：已有读数的原样留着、ts 不动，只标上 error 和 error_at（前端写「最近一次查询失败」）；
从来没查到过的存一份只有 error 的。查询是阻塞的本机 HTTP，调用的地方放进线程里跑（usage_probe.probe）。
"""
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

VENDOR = "awsquick"
TIMEOUT = 60   # quickproxy 那边自己限 45 秒（刷新令牌加问 user-info），这里多留一点


def is_aws(account: str) -> bool:
    from core.instance import API
    return (API.get(account) or {}).get("vendor") == VENDOR


def accounts() -> list[str]:
    """号表里全部 Amazon Quick 的号（含下架的，调用的地方自己按 BANNED 筛）"""
    from core.instance import API
    return [a for a, c in API.items() if (c or {}).get("vendor") == VENDOR]


def config_candidates(account: str) -> list[Path]:
    from core.instance import API, DATA, SELF_FILE
    own = (API.get(account) or {}).get("quickproxy_config")
    return ([Path(os.path.expanduser(own))] if own else []) + [
        SELF_FILE.parent / account / "quickproxy" / "config.json",
        DATA / "aws" / account / "quickproxy" / "config.json"]


def endpoint(account: str, paths: list[Path] | None = None) -> tuple[int, str | None]:
    """这个号的 quickproxy 听哪个本机端口、本地钥匙是什么。配置是查看器自己这个系统用户的文件，用 pathlib 读（同 GPT 的 Codex 登录）"""
    for p in paths if paths is not None else config_candidates(account):
        try:
            conf = json.loads(p.read_text())
        except FileNotFoundError:
            continue
        except PermissionError:
            raise RuntimeError(f"查看器没有权限读 {account} 的 quickproxy 配置，额度查不了，请联系管理员") from None
        except (OSError, ValueError) as e:
            raise RuntimeError(f"{account} 的 quickproxy 配置读不了（{type(e).__name__}）") from None
        host, _, port = str(conf.get("addr") or "").rpartition(":")
        if host not in ("127.0.0.1", "localhost") or not port.isdigit():
            raise RuntimeError(f"{account} 的 quickproxy 不是只听本机端口，额度查询不连它")
        keys = [k.strip() for k in conf.get("api_keys") or [] if isinstance(k, str) and k.strip()]
        return int(port), (keys[0] if keys else None)
    raise RuntimeError(f"查看器这边找不到 {account} 的 quickproxy 配置，额度查不了，请联系管理员")


def _num(obj, key):
    v = obj.get(key) if isinstance(obj, dict) else None
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def parse(body) -> dict:
    """GET /v1/quota 的回包 → 存进 balance/<号>.json 的那份。一个 quickproxy 只该有一个启用的号，多了就分不清是谁的，报错不猜"""
    items = body.get("accounts") if isinstance(body, dict) else None
    if not isinstance(items, list) or not items:
        raise RuntimeError("quickproxy 的账号库里没有启用的号")
    if len(items) > 1:
        raise RuntimeError(f"quickproxy 的账号库里有 {len(items)} 个启用的号，额度对不上是哪一个")
    item = items[0] if isinstance(items[0], dict) else {}
    if item.get("error"):
        raise RuntimeError("Amazon Quick 查额度失败：" + " ".join(str(item["error"]).split())[:200])
    u = item.get("usage")
    if not isinstance(u, dict):
        raise RuntimeError("quickproxy 回的额度格式认不出")
    m, s = u.get("monthlyUsage"), u.get("sessionUsage")
    month = {"used": _num(m, "usedPercentage"), "available": _num(m, "availableUnits"),
             "provisioned": _num(m, "provisionedUnits"), "resets_at": _num(m, "resetsAt")} if isinstance(m, dict) else None
    session = {"used": _num(s, "usedPercentage"), "resume_min": _num(s, "resumeInMinutes")} if isinstance(s, dict) else None
    if month is None and session is None:
        raise RuntimeError("Amazon Quick 回的信息里既没有本月额度也没有会话额度")
    if month and month["resets_at"] and month["resets_at"] > 1e11:   # 实测是 unix 秒；别的单位不猜
        raise RuntimeError("Amazon Quick 本月额度的重置时刻单位认不出")
    sub, ent = u.get("subscription"), u.get("entitlementStatus")
    return {"kind": VENDOR, "entitlement": ent if isinstance(ent, str) else None,
            "plan": sub.get("subscriptionType") if isinstance(sub, dict) and isinstance(sub.get("subscriptionType"), str) else None,
            "overage": u.get("overageEnabled") if isinstance(u.get("overageEnabled"), bool) else None,
            "month": month, "session": session, "checked_at": _num(body, "checked_at")}


def query(account: str, paths: list[Path] | None = None) -> dict:
    """问这个号的 quickproxy 要额度（本机直连，不走出网代理；quickproxy 自己经代理去问 Amazon Quick）。出错抛 RuntimeError，说明里不带钥匙"""
    port, key = endpoint(account, paths)
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/quota",
                                 headers={"Accept": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=TIMEOUT) as r:
            body = json.load(r)
    except urllib.error.HTTPError as e:
        why = {404: "这个号的转换程序还是旧版本，没有额度查询，需要管理员更新", 401: "转换程序不认查看器手里的钥匙，请联系管理员"}
        raise RuntimeError(f"{account} 查额度回了 {e.code}：{why.get(e.code, e.reason)}") from None
    except (OSError, ValueError) as e:
        raise RuntimeError(f"连不上 {account} 的转换程序（127.0.0.1:{port}），额度没查到：{type(e).__name__}") from None
    return parse(body)


def allow_rewrite(account: str, cid: str):
    """用户点了确定整段重写（convo.routes.answer_rewrite）：给这个号的 quickproxy 一次许可（POST /v1/rewrite/allow），
    它下一次碰到这个会话要整段重写时就放行一次。出错抛 RuntimeError，说明里不带钥匙"""
    port, key = endpoint(account)
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/rewrite/allow", data=json.dumps({"id": cid}).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {key}"} if key else {})})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=TIMEOUT) as r:
            r.read()
    except urllib.error.HTTPError as e:
        why = {404: "这个号的转换程序还是旧版本，不认整段重写的确认，需要管理员更新", 401: "转换程序不认查看器手里的钥匙，请联系管理员"}
        raise RuntimeError(f"{account} 没收下整段重写的确认（{e.code}：{why.get(e.code, e.reason)}）") from None
    except OSError as e:
        raise RuntimeError(f"连不上 {account} 的转换程序（127.0.0.1:{port}），整段重写的确认没送到：{type(e).__name__}") from None


def mark_error(account: str, why: str, balance_dir: Path):
    """查不到：已有读数的留着、只标上 error（ts 不动，前端照旧写那是几分钟前的数），没有读数的存一份只有 error 的。不往历史里写"""
    path = balance_dir / f"{account}.json"
    try:
        rec = json.loads(path.read_text())
    except (OSError, ValueError):
        rec = {}
    now = time.time()
    rec = {**rec, "error": why, "error_at": now} if rec.get("kind") == VENDOR and (rec.get("month") or rec.get("session")) \
        else {"kind": VENDOR, "error": why, "error_at": now, "ts": now, "account": account, "source": "error"}
    balance_dir.mkdir(exist_ok=True)
    tmp = balance_dir / f".{account}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(rec, ensure_ascii=False))
    tmp.replace(path)


def probe(account: str, source: str) -> dict:
    """查一次、存盘（同步，调用的地方放进线程）。查到了整份换掉（旧的 error 一起去掉），查不到标上 error 再把原因抛出去"""
    from accounts.usage_probe import BALANCE_DIR, save_balance
    try:
        rec = query(account)
    except RuntimeError as e:
        mark_error(account, str(e), BALANCE_DIR)
        raise
    save_balance(account, rec, source)
    return rec
