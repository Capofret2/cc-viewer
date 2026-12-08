"""首句额度检查的一次性结果；依据变化、超时或不能认出原消息时照旧重算。"""
import hashlib
from itertools import islice
import os
import time
from core import api_calls, calls, instance, quota, rates
from core.instance import DATA
from ledger import users, reserve, traffic_quota
from extapi import api_gateway

TTL = 3.0


def _stamp(path):
    try:
        s = os.stat(path)
        return s.st_ino, s.st_mtime_ns, s.st_size
    except FileNotFoundError:
        return None


def _times(value, out):
    if isinstance(value, dict):
        for k, v in value.items():
            if k in ("start", "until", "resets_at", "resetsAt") and isinstance(v, (int,float)):
                out.append(float(v))
            elif isinstance(v, (dict,list)):
                _times(v,out)
    elif isinstance(value,list):
        for v in value:
            _times(v,out)


def basis(path, payer, account, model):
    """只读版本和内存依据，不扫描会话正文或计算余额；不稳定时不用快路。"""
    account = instance.base_account(account)
    now = time.time()
    sid = path.stem if path else ""
    try:
        from convo import chat
        # 别的会话还在消费这个号时，用量能在文件追加中增长，不能仅凭调用条数复用放行。
        if any(d.session_id != sid and instance.base_account(d.account) == account and d.running
               for d in tuple(chat.LIVE)) or api_gateway.held(account):
            return None
        if not reserve._lock.acquire(blocking=False):
            return None
        try:
            boundaries = []
            for b in reserve.batches:
                if b.get("account") == account:
                    _times(b,boundaries)
            rv = (reserve._file_off,reserve._cancel_off,len(reserve.batches),len(reserve.cancelled),
                  len(reserve.uses),reserve.promo_gen)
        finally:
            reserve._lock.release()
        cached = calls._files.get(calls.Path(path)) if path else None
        if path and cached is None:
            return None
        table = cached.get("calls",{}) if cached else {}
        last = []
        for mid in islice(reversed(table),5):
            row = table[mid]
            last.append((mid,row.get("model"),row.get("ts"),tuple(row["use"].get(k,0) for k in ("in","cw","cr","out"))))
            if row.get("ts") is not None:
                boundaries.append(api_calls.stamp(row["ts"])+reserve.CACHE_TTL)
        qfiles = tuple((name,key) for name,(key,snap) in tuple(quota._quota_files.items())
                       if (snap.get("account") or name[:-5]) == account)
        for name,key in qfiles:
            cached = quota._quota_files.get(name)
            if cached:
                _times(cached[1],boundaries)
        events = tuple((e.get("type"),e.get("ts"),e.get("utilization"),e.get("resetsAt"))
                       for e in tuple(quota.quota_log) if e.get("account") == account)
        boundaries.extend(float(e[3]) for e in events if isinstance(e[3],(int,float)))
        pins = (quota.QUOTA_DIR,reserve.FILE,reserve.CANCEL_FILE,reserve.USE_FILE,reserve.OWNER_PROMO_FILE,
                DATA/"users.json",DATA/"grants.jsonl",DATA/"grant_plans.json",DATA/"ctx_hidden"/f"{sid}.jsonl")
        versions = tuple(_stamp(p) for p in (*pins,DATA/"api_usage.jsonl",DATA/"quota_history.jsonl"))+tuple(_stamp(quota.QUOTA_DIR/name) for name,key in qfiles)
        if isinstance(instance.EXPIRES.get(account),(int,float)):
            boundaries.append(float(instance.EXPIRES[account]))
        rows = api_calls.INDEX.by_acc.get(account,())
        return (payer,account,model,getattr(users,"_owners_ver",0),getattr(users,"_ledger_gen",{}).get(payer,0),
                len(table),tuple(last),qfiles,events,rv,versions,len(rows),rows[-1] if rows else None,
                api_gateway.held(account),hash(repr(rates.load())),hash(repr(getattr(instance,"_conf",None))),
                instance.plan_scale(account),instance.week_scale(account),instance.pts_per_five(account),
                tuple(t <= now for t in boundaries))
    except (OSError,ValueError,KeyError,RuntimeError,TypeError):
        return None


def check(fn, path, payer, account, model, nbytes, images, call_accounts):
    if images:
        return fn(path,payer,account,model,nbytes,images,call_accounts), None
    before = basis(path,payer,account,model)
    why = fn(path,payer,account,model,nbytes,images,call_accounts)
    after = basis(path,payer,account,model)
    ticket = None
    if not why and before is not None and before == after:
        ticket = {"path":path,"payer":payer,"account":account,"model":model,"basis":after,
                  "until":time.monotonic()+TTL}
    return why,ticket


def _last(d):
    last = getattr(d,"last_use",{}).get(None) or {}
    return last.get("mid"),last.get("model"),tuple((last.get("use") or {}).get(k,0) for k in ("in","cw","cr","out"))


def arm(d, ticket, text, images=None, extra=None, nonce=None):
    d._first_check = None
    # 钩子只给文本，认不全图片或附带消息时照旧检查，不猜。
    if (not ticket or images or extra or not nonce or ticket["account"] != d.account or
            ticket["model"] != d.model or getattr(d, "waiting_bg", lambda: False)()):
        return
    last = getattr(d,"last_use",{}).get(None)
    if last:
        row = calls._files.get(calls.Path(ticket["path"]),{}).get("calls",{}).get(last.get("mid"))
        if (row is None or row.get("model") != last.get("model") or
                any((row.get("use") or {}).get(k,0) != (last.get("use") or {}).get(k,0)
                    for k in ("in","cw","cr","out"))):
            return
    d._first_check = {**ticket,"prompt":hashlib.sha256(text.encode()).digest(),"nonce":nonce,
                      "results":d.results,"sid":d.session_id,"last":_last(d)}


def fast_guard(d, inp):
    if inp.get("agent_id"):
        return None
    ticket = getattr(d,"_first_check",None)
    d._first_check = None
    if not ticket or inp.get("hook_event_name") != "UserPromptSubmit" or d.blocked:
        return None
    prompt = inp.get("prompt")
    if not isinstance(prompt,str) or hashlib.sha256(prompt.encode()).digest() != ticket["prompt"]:
        return None
    if (getattr(d, "waiting_bg", lambda: False)() or
            getattr(d,"_guard_nonce",None) != ticket["nonce"] or _last(d) != ticket["last"] or
            time.monotonic() > ticket["until"] or d.results != ticket["results"] or
            d.session_id != ticket["sid"] or d.account != ticket["account"] or d.model != ticket["model"] or
            (getattr(d,"payer",None) or users.owner_of(d.session_id)) != ticket["payer"]):
        return None
    if basis(ticket["path"],ticket["payer"],d.account,d.model) != ticket["basis"]:
        return None
    return traffic_quota.check_driver(d)  # 流量限制仍核当前值，不跟着复用额度结论。
