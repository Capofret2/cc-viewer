"""点数单价：各模型每百万 token 算几个点（1 点 = 5 小时额度的 1%），输入、缓存写入、缓存命中、输出各一个。

存在 points_rates.json，后端只在这里读它：账本（users.py）和发给前端的配置（server.py 的 /api/config）都从这里取。
一个模型可以写成另一个模型的倍数（{"of": 模型, "ratio": 倍数}，被引的那个也可以是倍数），读的时候换算成四个单价，前端拿到的都是换算好的。
表里没有的模型不算点数。
GPT 模型例外：表里写的是 GPT 号 5 小时额度的 1%，读的时候乘 instance.GPT_SCALE 换成点（周额度同价，见 instance.py）。
按 token 付费的 API 号的模型（比如 DeepSeek）也例外：表里写的是官方价，元 / 百万 token，读的时候换成点，
收钱用的单价乘过 PRICE 以后正好是官方价（YUAN）。空闲时段的调用模型名带 peak.OFF，表里单写一条（高峰价的一半）。
"""
import json
from pathlib import Path

from core import peak
from core.instance import API, NATIVE, PAID_SINCE, GPT, GPT_SCALE, account_family, is_api_model, is_gpt_model, model_family

FILE = Path(__file__).parent.parent / "points_rates.json"
KEYS = ("in", "cw", "cr", "out")
# 收钱按单价的这个比例（0.66）：按单价算，一个号用满一周的花费比实际订阅成本高，
# 所以花钱的地方（账本、气泡和标题前的分、花费环形图、预定的价格）一律乘它。账本每次都按全部历史重算，过去的花费也跟着降；
# 发过的额度不动。额度的预测和拦截（reserve.py、server.limit_block）、拟合用的是额度本身，不乘它
PRICE = 0.66
# GPT 模型收钱再打三折（让 GPT 号用满一周的花费接近订阅成本，单价按模型、和号无关，所以所有 GPT 模型一起打折）。
# 和 PRICE 一样只动收钱、不动额度，账本按全部历史重算，以前的花费和预定也跟着变
GPT_PRICE = 0.3
# 1 点 = 5 分（前端 points.js 的 FEN）。API 号的模型按官方价收，不打 PRICE 的折：
# 表里的元乘 YUAN 换成点，收钱时再乘 PRICE，界面上写的分（× FEN）正好是官方价 × 100
FEN = 5
YUAN = 100 / FEN / PRICE
# 有的中转站的 Opus 5.5 渠道回包出现过点号写法；只共用已配置的账号价，不改变请求或原始模型名。
# 写在这个号的配置里（instance.json 的 api 里那个号）："price_aliases": {"claude-opus-5.5": "claude-opus-5-5"}，回包里的左边按右边的单价算


def _edge(name: str, key: str) -> bool:
    """key 是 name 的前缀，而且后面正好是结尾或「-」「[」：foo-1 认得 foo-1-high、带日期的、带 [1m] 的，
    不认 foo-1x。中转站回包里的模型名常接着它自己的后缀（比如回 foo-1-high，
    整串对不上单价，请求会被拦下），号自己的价按这条查：下面的 api_price、rate 带号后缀的一支，前端 points.js 的 ownKey 同一条"""
    return name.startswith(key) and (len(name) == len(key) or name[len(key)] in "-[")


def _longest(names, name: str) -> str | None:
    hits = [k for k in names if _edge(name, k)]
    return max(hits, key=len) if hits else None


def api_price(account, model):
    """号配置里的原始单价（元 / 百万 token）。先认别名、精确查；查不到按 _edge 取最长的前缀（别名也算），
    和 rate 查「模型@account=号」口径一样：billing_model、platform_costs 的估价都走这里"""
    config = NATIVE.get(account) or API.get(account, {})
    bare = (model or '').split('@account=')[0].split('[')[0]
    table, aliases = config.get('rates', {}), config.get('price_aliases', {})
    priced = aliases.get(bare, bare)
    if priced not in table:
        hit = _longest([*table, *aliases], bare)
        priced = aliases.get(hit, hit)
    return table.get(priced)


# 长上下文分档（比如中转站的 GPT-6 Astra）：号的单价里多写一段 "long": {"over": 门槛, in, out, cr, cw, 有一小时价再写 cw1h}，
# 一次调用的完整输入（未命中输入 + 缓存写入 + 缓存命中）超过门槛，这一整笔都按长档的单价算，和平台「完整输入长度 ≤ 272K 为 standard」一致。
# 门槛按 token 个数写（272K 写 272000，平台没说 K 是 1000 还是 1024，按 1000 算）
def whole_input(use) -> int:
    return (use.get("in") or 0) + (use.get("cw") or 0) + (use.get("cr") or 0)


def tier_row(row: dict, use) -> dict:
    """号配置里的原始单价（元 / 百万 token）按这次调用的完整输入选档：超过门槛用 long 那一段，没有分档或没超就是原样。"""
    long = row.get("long")
    return long if long and use is not None and whole_input(use) > long["over"] else row


def tiered(r: dict, use) -> dict:
    """load 出来的单价表里的一行按这次调用选档（长档的几项存成 long_in 这样的键，门槛是 over）。"""
    if r and "over" in r and use is not None and whole_input(use) > r["over"]:
        return {**r, **{k: r["long_" + k] for k in (*KEYS, "cw1h") if "long_" + k in r}}
    return r


# 按时段计价的模型（peak.MODELS）号自己配价时，空闲时段的价写成高峰价的倍数："offpeak": 0.5。
# 同一个模型在不同套餐下的峰谷扣法可能不同（如空闲时段按 1/3 或一半计费），因此允许按账号单独指定空闲倍数
def _check_offpeak(account, model, row):
    off = row.get("offpeak")
    if off is None:
        return
    if not peak.priced(model) or isinstance(off, bool) or not isinstance(off, (int, float)) or not 0 < off <= 1:
        raise ValueError(f"{account} 的 {model} 写了 offpeak：只有按时段计价的模型能写，要是 0 到 1 之间的倍数")


def _check_long(account, model, row):
    long = row.get("long")
    if long is None:
        return
    if not isinstance(long, dict) or not isinstance(long.get("over"), int) or long["over"] <= 0 or any(k not in long for k in KEYS):
        raise ValueError(f"{account} 的 {model} 长上下文单价要写 over（正整数 token 数）和 in、out、cr、cw")


def sub_gpt(key: str) -> bool:
    """按订阅 GPT 号的口径计价的 GPT 模型（额度换算、收钱再打 GPT_PRICE 的折）。号自己配了价的（比如中转站的 gpt-6-astra@account=某号）
    按平台标价收，不吃这个折。"""
    return is_gpt_model(key) and "@account=" not in key


# 换算好的单价表，收钱用的和算额度用的各一份：是 → ((文件修改时间, 大小), 表, 模型名 → rate 查到的那一行)。
# platform_costs.quote 这类地方每次调用都要一份，一个会话几百次调用，每次重读文件、重新换算，总览冷算时要多花一秒多。
# 第三样记 rate 的结果：rate 每次都把整张表的键挨个比一遍前缀，账本、统一汇总每算一次调用就查一次，冷启动时光这一步
# 就占全局锁约 5%。表只读不改，同一个模型名查出来的永远是同一行，记下来就不用再比
_tables: dict[bool, tuple[tuple[int, int], dict, dict]] = {}


def load(price: bool = False) -> dict[str, dict]:
    """{模型: {in, cw, cr, out}}。文件不在就是还没有单价；在却读不了、格式不对就报错，不能当成没有。
    price 为真时是收钱用的单价（乘过 PRICE，GPT 模型再乘 GPT_PRICE）；算额度用不乘的。
    文件没变就给上次换算好的那份（改单价照旧不用重启），大家拿到的是同一个对象，只读不改；号的单价只在启动时读，不用算进依据。
    先取依据再读文件：读的时候文件又变了，存下的依据就是旧的，下次自然对不上"""
    price = bool(price)
    try:
        st = FILE.stat()
    except FileNotFoundError:
        return {}
    key = (st.st_mtime_ns, st.st_size)
    hit = _tables.get(price)
    if hit and hit[0] == key:
        return hit[1]
    table = _build(price)
    _tables[price] = (key, table, {})
    return table


def _build(price: bool) -> dict[str, dict]:
    """读文件换算出一份单价表，说明见 load"""
    try:
        raw = json.loads(FILE.read_text())
    except FileNotFoundError:
        return {}
    out = {k: v for k, v in raw.items() if not k.startswith("_") and "of" not in v}
    # 倍数可以套倍数（比如 GPT 的快速档写成普通档的倍数，普通档又是 gpt-6-sol 的倍数），一轮轮换算到全部有数
    todo = {k: v for k, v in raw.items() if not k.startswith("_") and "of" in v}
    while todo:
        ready = {k: v for k, v in todo.items() if v["of"] in out}
        if not ready:
            raise ValueError(f"points_rates.json 里这些模型写的 of 找不到或者互相套成了圈：{sorted(todo)}")
        for k, v in ready.items():
            out[k] = {f: out[v["of"]][f] * v["ratio"] for f in KEYS}
            del todo[k]
    out = {k: {f: v[f] * (GPT_SCALE if is_gpt_model(k) else YUAN if is_api_model(k) else 1) for f in KEYS} for k, v in out.items()}
    # 中转和订阅可以返回同一个模型名：账号价单独建计价键，绝不覆盖订阅的单价。
    for account, config in {**API, **NATIVE}.items():
        for model, row in config.get("rates", {}).items():
            _check_long(account, model, row)
            long = row.get("long")
            out[billing_model(model, account)] = {**{k: row[k] * YUAN for k in KEYS},
                                                **({"cw1h": (row["cw1h"] - row["cw"]) * YUAN} if "cw1h" in row else {}),
                                                **({"over": long["over"], **{"long_" + k: long[k] * YUAN for k in KEYS},
                                                    **({"long_cw1h": (long["cw1h"] - long["cw"]) * YUAN} if "cw1h" in long else {})}
                                                   if long else {}),
                                                'yuan': YUAN,
                                                **({"estimate_only": 1} if config.get("cost_audit") else {})}
            _check_offpeak(account, model, row)
            if "offpeak" in row:
                # 空闲时段的调用模型名带 peak.OFF，billing_model 留着它：单写一条「模型@offpeak@account=号」，各项单价乘倍数
                full = out[billing_model(model, account)]
                out[f"{model}{peak.OFF}@account={account}"] = {
                    k: v * row["offpeak"] if k in (*KEYS, "cw1h") or k.startswith("long_") else v for k, v in full.items()}
        for alias, model in config.get('price_aliases', {}).items():
            if model in config.get('rates', {}):
                out[f'{alias}@account={account}'] = dict(out[billing_model(model, account)])
    # 智谱等原生 API 模型也能按远端实扣展示；换算只作用于金额，不再按峰谷乘一遍。
    for model, row in out.items():
        if is_api_model(model):
            row['yuan'] = YUAN
        elif sub_gpt(model):
            # 远端统一结算的 GPT 号也按那边已折扣的金额展示：收钱的表要再乘 GPT_PRICE，这里先除掉，免得金额被打两次折
            row['yuan'] = YUAN / GPT_PRICE
    if price:
        # 门槛 over 是 token 个数，不是钱，不乘
        out = {k: {f: value if f == "over" else value * PRICE * (GPT_PRICE if sub_gpt(k) else 1) for f, value in v.items()}
               for k, v in out.items()}
    return out


def billing_model(model: str, account: str | None) -> str:
    """只给统计用的模型名加账号后缀；发给上游的模型名和原始记录不改。
    号自己配了单价表的（中转站），回包里不管是哪个模型都按这个号查价：表里没有的也带后缀，查出来就是没有单价，
    不能按同名模型退回订阅号的单价（那样会按订阅表凑出一行，整本账报错）。
    空闲时段的后缀（peak.OFF）去掉 [1m] 时也留着，号自己的空闲价（offpeak）按它查；号没配空闲价时就是没有单价"""
    head = (model or "").split('@account=')[0]
    bare = head.split("[")[0]
    if head.endswith(peak.OFF) and not bare.endswith(peak.OFF):
        bare += peak.OFF
    if account in NATIVE or api_price(account, bare) is not None or API.get(account, {}).get('rates'):
        return f"{bare}@account={account}"
    return model


def native_model(model, account, ts):
    """原生历史永不套后来的新价；缺归属、缺时刻或生效前都使用明确未定价的键。"""
    from datetime import datetime
    try:
        if type(ts) in (int, float):when = float(ts)
        else:
            parsed = datetime.fromisoformat(ts.replace('Z', '+00:00'))
            when = parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, TypeError, AttributeError):
        when = None
    import math
    if when is not None and not math.isfinite(when):when = None
    tag = account if account in NATIVE else 'native-unpriced-' + account if account else 'native-unassigned'
    if account in NATIVE and (when is None or when < PAID_SINCE[account]):tag = 'native-history'
    return (model or '').split('@account=', 1)[0] + '@account=' + tag


def price_of(account: str | None) -> float:
    """预定按这个号的额度折成点数，收钱时乘的比例：GPT 号的额度只能给 GPT 模型用，和 GPT 模型的单价一起打折。"""
    return PRICE * (GPT_PRICE if account in GPT else 1)


# CLI 认的模型简称：号的设置里写的是 opus[1m] 这类，launch_model 照它带 --model，CLI 换成这一族的全名去请求。
# 查单价一律经过下面的 rate，在这里认简称：续接也明确带简称，各处分别认的话，简称会漏到预测拦截（来回换号）、
# 开子会话（报「模型 opus[1m] 不可用」）、会话冷热（估不出）好几处，一处处补总有漏的
CLI_ALIASES = ("opus", "sonnet", "haiku", "fable")


def rate(table: dict, model: str) -> dict | None:
    """table 里这个模型的单价行，查法见 _rate。表是 load 给的，查过的模型名直接拿记下的（见 _tables）；别的表照旧现查"""
    for hit in tuple(_tables.values()):   # 先拷一份：别的线程第一次 load 另一种表时会往里加键
        if hit[1] is table:
            memo = hit[2]
            if model in memo:
                return memo[model]
            out = memo[model] = _rate(table, model)
            return out
    return _rate(table, model)


def _rate(table: dict, model: str) -> dict | None:
    """模型名后面可能带日期或 [1m]：取最长的前缀匹配，和前端 points.js 一样。
    带号后缀的（billing_model）只在这个号自己的价里找：号要整串相同，模型名按 _edge 取最长前缀（后面得是结尾或「-」「[」），
    中转站自己接了后缀的名字（foo-1-high@account=号）照样查得到；不拿订阅单价、也不拿别的号的价充数。
    以前带号的也是整串 startswith，号后缀接在模型名后面，模型名一带后缀就对不上，号名是另一个号的前缀时（api1、api11）还会串价。
    不带号后缀的照旧整串取最长前缀。CLI 简称（opus[1m]）按这一族最新的全名查，表里没有这一族就是没有单价。"""
    model = model or ""
    if "@account=" in model:
        bare, account = model.split("@account=", 1)
        own = {}
        for k in table:
            name, tag, acct = k.partition("@account=")
            if tag and acct == account:
                own[name] = k
        hit = _longest(own, bare)
        return table[own[hit]] if hit else None
    hits = [k for k in table if model.startswith(k) and "@account=" not in k]
    if not hits and (fam := model.split("[")[0]) in CLI_ALIASES:
        names = [k for k in table if k.startswith(f"claude-{fam}-") and "@" not in k]
        return table[max(names)] if names else None
    return table[max(hits, key=len)] if hits else None


def _yuan_of(table: dict) -> float:
    """这张表里一元合几点：带 yuan 的行（API 号的模型、号自己的价）都是同一个数（price 表乘过 PRICE），
    订阅 GPT 那几行在不收钱的表里另除了 GPT_PRICE，不取。模型没有单价、只有平台实扣时按它换算。"""
    for k, r in table.items():
        if "yuan" in r and not sub_gpt(k):
            return r["yuan"]
    raise ValueError("单价表里没有按元计价的模型，换算不了平台实扣")


def cost(table: dict, c: dict) -> float:
    """一次调用（{model, use}）按这张单价表合多少点；有平台实扣（charge_yuan）就按实扣，没有单价也照算；
    既没有单价又没有实扣的是 0（这种调用 use 里记着 unpriced_calls，账本另记成「单价未知、等实扣」）。"""
    r = tiered(rate(table, c["model"]), c["use"])
    if "charge_yuan" in c["use"]:
        return c["use"]["charge_yuan"] * (r["yuan"] if r and "yuan" in r else _yuan_of(table))
    if r and "@account=" in c["model"] and c["use"].get("cw1h", 0) and "cw1h" not in r and not r.get("estimate_only"):
        raise ValueError(f"{c['model']} 返回一小时缓存写入，但尚未配置对应价格，不能计费")
    return (sum(c["use"][k] * r[k] for k in KEYS)
            + c["use"].get("cw1h", 0) * r.get("cw1h", 0)) / 1e6 if r else 0.0


def write_vs_read(model: str | None, account: str | None) -> int | None:
    """按现行单价，同样多的 token 写入一次抵得上命中几次（取整）：拉起会话时填进分身还是子会话那段提示词（chat.VIEWER_SUB），
    让 AI 掂量分身（每一步命中整段上下文）和子会话（要用的东西重新写一遍）哪个划算。号配了一小时写入价的按一小时算（分身、子会话都用一小时缓存）；
    Claude 订阅号的单价表只有一种写入价，就用它。没传模型（照号的默认跑）时看这个号那一家的全部模型，算出来都一样才用；
    查不到单价、对不上就是 None，那句话整句不写，不拿别的数凑。"""
    table = load()
    if model:
        rows = [rate(table, billing_model(model, account))]
    else:
        fam = account_family(account)
        rows = [r for k, r in table.items()
                if (k.endswith(f"@account={account}") if account in API else "@" not in k and model_family(k) == fam)]
    found = {round((r["cw"] + r.get("cw1h", 0)) / r["cr"]) for r in rows if r and r.get("cr")}
    return found.pop() if len(found) == 1 else None


def unpriced(model: str | None) -> str:
    """这个模型表里没有单价就返回拦下的说明，有就是空字符串。没有单价的模型花了额度却不计费、也估不出预测拦截要的花费，
    所以直接拦下：起因是 CLI 被安全检查挡下一次回复后，自己退回了旧的 claude-opus-5 接着跑，
    那一串请求全都没算钱。这句 AI 也看得到，只说模型，不提查看器和号。读不了单价表照样往外抛，由调用的地方拦下。"""
    table = load()
    if not model or rate(table, model):
        return ""
    fam = model_family(model)
    ok = "、".join(sorted(k for k in table if model_family(k) == fam and "@" not in k))   # 空闲时段那一条不是能选的模型
    return f"模型 {model} 不可用，已停止。请使用 /model 切换到可用模型（{ok}）后继续"
