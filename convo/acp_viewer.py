"""Antigravity适配原查看器：复用账号选择、Birth/Tab、记录、侧栏及推送。
只保留原生会话映射和驱动差异；普通Claude/GPT分支调用原实现。
驱动有两套，由文件末尾的 USE_PRINT 选：非交互模式（agy -p stream-json，convo/agy_print.py，默认）
和原来的 ACP（AcpDriver，`agy acp`）。账号表、镜像记录、新建、侧栏两套共用。
"""
from __future__ import annotations
import asyncio
import base64
import binascii
import contextlib
import difflib
import hashlib
import json
import os
import time
import types
import uuid
from datetime import datetime, timezone
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from convo import antigravity as ag
from convo import personas, routes
from tools import todos
from core import files, hostfs, push, runtime, tabs as tabmod
from core import calls
from ledger import users
from core.web import who, full_only, used_tab, seen_tab, hidden_from, check_paid as base_check_paid
from private import isolation

BASE = {}
INSTALLED = False
DRIVERS = {}
KNOWN = set()
ACCOUNT_NAMES = set()
# 反重力号的模型表不写死：按号从 `agy models` 现取、缓存、存盘（antigravity.models_table，避免上游模型列表变动导致写死的表失效）。
# 菜单只列基础名，思考强度另选（antigravity.model_groups）：有几档的模型一律带 --effort（没选过用 high），只有一档的不带。
# 默认模型是 Gemini 4 Hydrogen + high；这个号的表里没有它就用表里第一项。
DEFAULT_MODEL = 'gemini-4-hydrogen'
DEFAULT_LABEL = 'Gemini 4 Hydrogen'
DEFAULT_EFFORT = 'high'


def native_visible(row,me):
    if me is None:return False
    if me.admin:return True
    owner=row.get('owner') or ag.instance.OWNERS.get(row['label'],(None,))[0]
    if owner:return bool(me.name) and (owner==me.name or row.get('public') is True)
    return not hostfs.SPLIT   # 同UID旧内测保留原规则；新的双UID未归属登记只给查看器账号


def check_paid(me,sid,account):
    row=account_row(account)
    if row and not native_visible(row,me):raise HTTPException(404,'此原生账号不存在或不可用')
    return base_check_paid(me,sid,account)


def native_choices(me,model=None):
    """ccsub 号、ccsub new --fresh --model <反重力模型>（family.routes 调，线程里）：这个人此刻能点名的原生反重力号和各池给他剩多少。
    看不到的号（native_visible）不列也不提；能用的在前，给了 model 的认它的在前，再按 model 所在的池（没给按 Gemini 池）实际还能用的量多的在前
    （剩的百分比乘这一池的换算，见下面 rank），
    数同网页账号表那一池（agy_pool 经 room_for：别人的预定算已用，读数以后的消耗补上）。
    每项 {name, pools: {池的叫法: 剩几%，没读数是 None}, week: 只受本周额度限制的池（pools 里写的是本周剩几%）, knows: 认不认 model（没给是 None，从没取到过模型表算不认）, why_not: 用不了的原因或 None,
    models: 能用的模型（基础名，同网页模型菜单；从没取到过表是空的）}。"""
    if not ag.enabled():return []
    from accounts import agy_pool
    from core.quota import can_pay,room_for
    now=time.time();want=(agy_pool.pool_of_model(model) if model else None) or 'gemini';out=[]
    for name in sorted(ag.instance.NATIVE):
        try:row=account_row(name)
        except HTTPException:continue
        if not row or not native_visible(row,me):continue
        why=None
        try:base_check_paid(me,None,name);active_account(name)
        except HTTPException as e:why=str(e.detail)
        pools,rank,week={},None,[]
        for p,label in agy_pool.POOLS.items():
            k=agy_pool.key(name,p)
            try:sp,_=room_for(me.name,k,now,pay=can_pay(me.name,k))
            except Exception as e:   # 一个池算不出来不能让整份列表出错：当成没读数，原因写进日志
                print(f'ccsub 号：反重力号 {name} 的 {label} 池剩余没算出来：{type(e).__name__}: {e}',flush=True);sp=None
            # sp['total'] 是按 5 小时百分点算的；只受本周额度限制的池（例如免费档的 Gemini 池只有本周读数，在 WEEK_ONLY 里）它是本周剩的折成 5 小时百分点，
            # 直接展示会超过 100%，所以这种池乘回 five_in_week，写本周剩多少（同网页账号表画本周）
            weekly=k in ag.instance.WEEK_ONLY
            if weekly:week.append(label)
            pools[label]=None if sp is None else max(0,round(sp['total']*(agy_pool.five_in_week(k) if weekly else 1)))
            # 排法按实际还能用的量：5 小时百分点乘这一池 1% 合多少点（agy_pool.pts_per_five，按套餐、档位，20 倍档是 5 倍档的 4 倍），
            # 不再只比百分比（高倍档剩 99% 的实际余量比低倍档剩 100% 宽裕得多）
            if p==want and sp is not None:rank=max(0.0,sp['total'])*agy_pool.pts_per_five(k)
        rows=ag.models_table(row['id'],wait=False);models=[v for v,_,_ in ag.model_groups(rows)] if rows else []
        knows=None
        if model:
            knows=bool(rows) and (ag.model_ok(model,[m for m,_ in rows]) or any(model==v for v,_,_ in ag.model_groups(rows)))
        out.append({'name':name,'pools':pools,'week':week,'knows':knows,'why_not':why,'rank':rank,'models':models})
    out.sort(key=lambda c:(c['why_not'] is not None,c['knows'] is False,-(c['rank'] if c['rank'] is not None else -1),c['name']))
    return out


def row_id_of(name):
    """网页上的反重力号名 → 号编号；不是反重力号返回 None。"""
    try:row=account_row(name)
    except HTTPException:return None
    return row['id'] if row else None


def groups_of(row_id,wait=False):
    """这个号按基础名并好的模型表 [(值, 名字, [档位…])]（antigravity.models_table + model_groups，默认不等现取）；从没取到过返回 []。"""
    return ag.model_groups(ag.models_table(row_id,wait=wait)) if row_id else []


def models_for(row_id,wait=False):
    """网页菜单（同 groups_of）；从没取到过就只有默认模型那一项、不知道有几档（选了由 agy 自己说认不认）。"""
    return groups_of(row_id,wait) or [(DEFAULT_MODEL,DEFAULT_LABEL,[])]


def default_model(row_id):
    """这个号新建会话的默认模型：表里有 DEFAULT_MODEL 就用它，没有用表里第一项。"""
    rows=models_for(row_id)
    return DEFAULT_MODEL if any(v==DEFAULT_MODEL for v,_,_ in rows) else rows[0][0]


def default_for(name):return default_model(row_id_of(name))


def split_model(name,model):
    """号 name 上这个模型编号拆成 (基础名, 编号里带的档位, 这个基础名有哪几档)：菜单只列基础名，旧会话存的、ccmodel 和 --model 写的可能带档位
    （gemini-4-hydrogen-high → gemini-4-hydrogen + high）。只有一档的、表里没有的、从没取到过表的照原样，档位 None、档位表 None（None 是不知道，[] 是只有一档）。"""
    rid=row_id_of(name)
    for v,_,tiers in (groups_of(rid) if rid and model else []):
        if model==v:return v,None,tiers
        if tiers and model.startswith(v+'-') and model[len(v)+1:] in tiers:return v,model[len(v)+1:],tiers
    return model,None,None


def effort_for(tiers,effort):
    """有几档的模型这一轮带哪档：定过的这档它有就用，没有用 high，再没有用第一档；只有一档的不带（agy 报 --effort is not supported）。"""
    if not tiers:return None
    return effort if effort in tiers else DEFAULT_EFFORT if DEFAULT_EFFORT in tiers else tiers[0]


def launch_pair(name,model,effort):
    """驱动起 agy 时真正带的 (--model, --effort)：带档位的拆开，定过的强度优先、没定过用编号里的档位、都没有用 high；
    只有一档的不带 --effort；不知道这个模型有几档（从没取到过表、表里没有）照原样带（以前的做法，由 agy 自己报原话）。"""
    base,tier,tiers=split_model(name,model)
    if tiers is None:return model,effort
    return base,effort_for(tiers,effort if effort in tiers else tier)


def model_known(name,model):
    """号 name 认不认这个模型（照上次取到的表，不等现取；基础名和带档位的编号都认，见 antigravity.model_ok）。从没取到过表就不拦，由 agy 报原话。"""
    if not model:return False
    rid=row_id_of(name);rows=ag.models_table(rid,wait=False) if rid else []
    return not rows or ag.model_ok(model,[m for m,_ in rows]) or any(model==v for v,_,_ in ag.model_groups(rows))


def model_choices(name):
    return '、'.join(v+(f'（思考强度 {"/".join(t)}）' if t else '') for v,_,t in models_for(row_id_of(name)))
ACP_MODES = ('default','plan')
MODES = ACP_MODES   # 文件末尾 use_print() 按选的驱动换成那套驱动的模式表
ROOT = ag.runtime_root() / 'viewer_projects'
router = APIRouter()


def account_row(name):
    if not ag.enabled() or not name:
        return None
    matches = ag.rows_by_label(name) if hasattr(ag, 'rows_by_label') else [r for r in ag.pool().values() if r['label'] == name]
    if len(matches) > 1:
        raise HTTPException(409, 'Antigravity账号名称重复，请先用命令更名，未替换任何登录。')
    return dict(matches[0]) if matches else None


def active_account(name):
    row = account_row(name)
    if not row:
        raise HTTPException(400, '找不到这个Antigravity账号')
    if not row['enabled'] or not row.get('authenticated'):
        raise HTTPException(409, '这个Antigravity账号已暂停或尚未完成官方登录')
    if hostfs.SPLIT and name not in ag.instance.NATIVE:raise HTTPException(409,'这个原生账号的计价配置尚未准备好')
    if hostfs.SPLIT and not row.get('verified'):raise HTTPException(409,'此号已登录，请先在账号页核对模型和额度；无需重复Google授权')
    if name in ag.instance.NATIVE and time.time()<ag.instance.PAID_SINCE[name]:raise HTTPException(409,'这个原生账号尚未到公测计价生效时间')
    if name in ag.instance.NATIVE and row.get('owner') and ag.instance.OWNERS.get(name,(None,))[0]!=row['owner']:raise HTTPException(409,'原生账号的号主与计费归属尚未对齐')
    return row


_root_pat: tuple = (None, '', '')


def _in_root(path) -> bool:
    """同 Path(str(path)).is_relative_to(ROOT)，规范绝对路径（含 /.cc_viewer、/.claude 等点开头目录）直接按前缀比。"""
    global _root_pat
    r = ROOT
    if r is not _root_pat[0]:
        s = str(Path(r))
        ok = s.startswith('/') and '//' not in s and '/./' not in s and '/../' not in s and not s.endswith(('/.', '/..'))
        _root_pat = (r, s if ok else '', ('/' if s == '/' else s + '/') if ok else '')
    _, exact, pref = _root_pat
    p = str(path)
    if exact and p.startswith('/') and '//' not in p and '/./' not in p and '/../' not in p and not p.endswith(('/', '/.', '/..')):
        return p.startswith(pref) or p == exact
    return Path(p).is_relative_to(r)


def is_tab(tab):
    """这个标签页现在是不是反重力会话：记录在镜像目录里的（一直是反重力的），或者从 Claude、GPT 切进来、记录还是那份 Claude 会话文件、号是反重力号的（switch_in）。"""
    if not ag.enabled():return False
    return _in_root(tab.session.path) or tab.account in ACCOUNT_NAMES


def native_sid(sid):
    return ag.enabled() and sid in KNOWN


def mirror_path(sid, cwd):
    import re
    project = re.sub(r'[^A-Za-z0-9]', '-', cwd)
    return ROOT / project / (sid + '.jsonl')


def append(path, meta, kind, **extra):
    ag.mkdir(path.parent)
    record = {'type':kind, 'engine':'acp', 'sessionId':meta['id'], 'cwd':meta['cwd'],
              'uuid':str(uuid.uuid4()), 'timestamp':datetime.now(timezone.utc).isoformat(), **extra}
    # ctxmap.BOUNDARY 按无空格的 "subtype":"compact_boundary" 找最后一次压缩分界，和 Claude Code CLI 一致用紧凑分隔符
    sep = (',', ':') if extra.get('subtype') == 'compact_boundary' else None
    with ag.native_open(path,'a') as f:
        f.write(json.dumps(record,ensure_ascii=False,separators=sep)+'\n')
    return record['uuid']   # 非交互驱动拿它接 parentUuid 链


def root_path():
    return hostfs.Path(str(ROOT))


def config_extend(result,me=None):
    if not ag.enabled(): return result
    result = dict(result)
    result['antigravity'] = False  # 旧独立面板撤掉，新的能力由原账号行标明。
    result['nativeAcp'] = True
    rows = list(result.get('accounts', []))
    pool = ag.pool()
    ACCOUNT_NAMES.clear(); ACCOUNT_NAMES.update(a['label'] for a in pool.values())
    for a in pool.values():
        if me is not None and (hidden_from(me,a['label']) or not native_visible(a,me)):continue
        if any(r['name'] == a['label'] for r in rows):
            raise HTTPException(409, '原生账号名称与现有账号冲突，未替换原账号。')
        needs_verify=hostfs.SPLIT and a.get('authenticated') and not a.get('verified')
        rows.append({'name':a['label'], 'engine':'acp', 'family':'antigravity', 'api':'Antigravity',
                     'gpt':False, 'paid':a['label'] in users.PAID, 'hidden':False, 'banned':not a['enabled'] or not a.get('authenticated') or needs_verify,
                     'note':'待模型与额度核对' if needs_verify else '已暂停或待登录' if not a['enabled'] or not a.get('authenticated') else '',
                     'proxy':None, 'effort':{'model':default_model(a['id'])}, 'costAudit':False, 'apiAccess':False,
                     'relay':{'models':[{'value':v,'label':n,'efforts':t} for v,n,t in models_for(a['id'])]}, 'noQuota':True, 'noDefault':True, 'modes':list(MODES),
                     'nativeFeatures':list(native_features())})
    result['accounts'] = rows
    return result


def reject_unsupported(body, allow_compact=False):
    # 图片和附件只有非交互驱动接了（with_uploads）；切回 ACP 驱动照旧拒发
    if not USE_PRINT and getattr(body,'images',None): raise HTTPException(400,'Antigravity图片输入暂未接入，这句话没有发送。')
    if not USE_PRINT and getattr(body,'files',None): raise HTTPException(400,'Antigravity附件上传暂未接入，请先只发送文字。')
    raw = getattr(body,'text','').lstrip()
    if raw.startswith('/'):
        if USE_PRINT and (raw.rstrip() == '/compact' or (raw.startswith('/compact') and raw[8:9].isspace())):
            if not allow_compact:
                raise HTTPException(400,'新会话还没有对话记录，无需压缩上下文。')
            if raw.rstrip() != '/compact':
                raise HTTPException(400,'Antigravity 的 /compact 不支持附加压缩说明（附加文字会被当成压缩后的新指令执行），请单独发送 /compact。')
            return
        if USE_PRINT:
            raise HTTPException(400,'Antigravity 仅接入 /compact 压缩上下文；定时任务请用会话里的 cctimer 命令。')
        raise HTTPException(400,'Antigravity斜杠命令暂未接入；定时任务请用会话里的 cctimer 命令。')


IMAGE_EXT={'image/png':'.png','image/jpeg':'.jpg','image/gif':'.gif','image/webp':'.webp'}


def check_images(images):
    """网页贴的图（[{media_type, data(base64)}]）先全部解出来：有一张不对就整句不发，不留半截文件。"""
    out=[]
    for k,im in enumerate(images or [],1):
        ext=IMAGE_EXT.get(im.get('media_type'))
        if not ext:raise HTTPException(400,f'第 {k} 张图片的格式（{im.get("media_type")}）Antigravity 暂不支持，这句话没有发送。')
        try:data=base64.b64decode(im.get('data') or '',validate=True)
        except (binascii.Error,ValueError):raise HTTPException(400,f'第 {k} 张图片的数据无法解码，这句话没有发送。')
        if len(data)>routes.MAX_UPLOAD:raise HTTPException(413,f'第 {k} 张图片大小为 {routes.size_text(len(data))}，超过上限 {routes.size_text(routes.MAX_UPLOAD)}，这句话没有发送。')
        out.append((ext,data,im))
    return out


def with_uploads(tab,text,images=None,files=None):
    """非交互模式的输入只收文字块，图片和附件都落盘让 agy 用 read_file 自己去读。
    回形针传的文件照 Claude 那样在话后面写明放在哪（routes.upload_note）；贴的图解码存进同一个上传目录，也在话后面写明路径。
    启动 agy 时 --add-dir 这个目录（agy_print.PrintDriver.launch_key）。返回交给 agy 的文字，和镜像记录里显示用的图片块
    （照 Claude Code 的格式，气泡里看得到图，以后切到 Claude 也能直接看图）。"""
    parts=[text.rstrip()] if text.strip() else []
    if files:parts.append(routes.upload_note(tab,files))
    shots,saved=[],[]
    got=check_images(images)
    if got:
        folder=routes.upload_dir(tab)
        try:folder.mkdir(parents=True,exist_ok=True)
        except OSError as e:raise HTTPException(500,f'无法在上传目录 {folder} 中保存图片：{e}')
        for ext,data,im in got:
            f,p=routes.open_new(folder,'贴图'+ext)
            with f:f.write(data)
            saved.append(f'{p}（{routes.size_text(len(data))}）')
            shots.append({'type':'image','source':{'type':'base64','media_type':im['media_type'],'data':im['data']}})
        parts.append(f'（通过网页贴了 {len(saved)} 张图片，已存成文件，请用 read_file 读取）\n'+'\n'.join(saved))
    return '\n\n'.join(parts),shots


def native_features():
    """新会话页、会话面板上反重力会话接了的几样（前端 chat.js 的 nativeHas 认它，旧后端不给就照旧藏起来）：只有非交互驱动接了。"""
    # queue：正在干活时用户发的话排在这一轮后面（say），前端据此在状态行写「新消息已排队」；没有这项的旧后端是先停再发，前端不写
    return ('effort','persona','todos','devices','fork','accountSwitch','accountSwitchModel','schedule','compact','queue') if USE_PRINT else ()


# 人设卡、工作设备在 Claude 会话里靠追加系统提示词（chat.session_prompt）；agy 的非交互模式没有这个参数（ACP 握手里才有 systemPrompt.append），
# 改成写进这个会话自己的说明目录里的 GEMINI.md、启动时 --add-dir 它（agy_print.PrintDriver.launch_key）：agy 会把加进来的目录根上的
# GEMINI.md、AGENTS.md 读进上下文，不用调工具；目录里的 .agents/rules/ 不读。
RULES_HEAD='# 网页查看器给这个会话的说明\n\n这份说明是网页查看器新建这个会话时写下的，请照着做，不要修改这个文件。'
CARD_RULE="""

用户给这个会话选了人设卡「{name}」，下面是卡上的内容，请照着做：

{text}"""
CARD_FILES="""

人设卡「{name}」还带了 {n} 份补充资料，放在下面的位置。需要时用 read_file 读，不用一开始就全部读完：
{lines}"""
NATIVE_NAME_RULE="""

会话的名字：
- 网页上的会话可以有个名字，用户自己能在网页上改。你可以用 `{cmd}` 给你所在的这个会话起名（给别的会话改名只在用户明确要求时用 `{group} name`）：`{cmd}` 不带参数显示现在的名字和是谁起的（用户自己起的、你起的、还没有名字），`{cmd} set <名字>` 起名。
- 名字要短：汉字和全角字符各算一个字，字母、数字和半角符号各算半个，加起来不超过 {width} 个字。写清楚这个会话在做什么就行，比如「会话起名接口」「SPAVR标注」。
- 这个会话还没有名字、而你这一轮本来就要调用工具干活时（分身、子会话开出来时查看器已经定好了名字，不用另起），顺手一起用 `{cmd} set <名字>` 按在做的事起个名字，不用问用户；只做文字回答时不专门为了起名调用工具（用户明确要你起名、改名时除外）。后来会话做的事变了，也可以改掉你自己起的名字。
- 现在的名字是用户自己起的，`set` 默认不覆盖，用户明确要你改的时候加 `--force`。用户点名要的名字超过长度时，告诉用户，请他自己在网页上改。
- 名字等这一轮结束以后才写进会话记录，在那之前 `{cmd}` 显示的是等着写进去的名字。"""


def rules_dir(sid):
    return ag.runtime_root()/'sessions'/sid/'rules'


def rules_dirs(sid):
    """agy 启动时要 --add-dir 的说明目录和人设卡补充资料目录（launch_key 里再滤掉不存在的）；没写说明、卡上没资料的不给。"""
    out=[]
    if (rules_dir(sid)/'GEMINI.md').is_file():out.append(rules_dir(sid))
    if (personas.of_session(sid) or {}).get('files'):out.append(personas.folder(sid))
    return out


def viewer_rule(sid):
    """网页功能的说明，同 Claude 会话追加提示词里 chat.viewer_prompt 那段；起名那段用反重力自己的 NATIVE_NAME_RULE（native=True 不给 VIEWER_NAME），
    写入一次抵命中几次那句不写（ratio=None：那个数按 Claude、GPT 的单价算）。"""
    from convo import chat
    return chat.viewer_prompt(False,chat.owner_admin(sid),None,native=True).strip()


def write_rules(sid,owner):
    """新建时写这个会话的 GEMINI.md：共用环境的说明（personas.instructions，Claude 会话追加提示词最前面的那份「关于这台机器」）、能用的工作设备（workdev.prompt）、会话起名（NATIVE_NAME_RULE，有人设卡套接字才给）、
    定时叫醒（timers.RULE，非交互驱动才有）和人设卡正文、补充资料在哪，写法照 chat.session_prompt。
    和 Claude 那边一样是新建时的快照：卡以后再改，这个会话不变；工作设备中途变了、聊久了还没起名由发话时附的 device_note 补上。
    待办不进这里：Claude 那边也不进提示词，只记从哪几条开出（todos.born）。没有要写的就不建。
    反重力会话没有独立环境（new 里直接拒掉），所以和共用环境的 Claude 会话一样拼入共用环境机器说明与网页功能说明（viewer_rule，即 chat.viewer_prompt）；
    读不到机器说明就抛错，和 Claude 那边一样不在缺少说明的情况下运行。"""
    from remote import workdev
    from convo import chat,naming,timers
    card=personas.of_session(sid) or {}
    files=card.get('files') or []
    machine=personas.instructions()
    viewer=viewer_rule(sid)
    dev=workdev.prompt(sid,owner).strip()
    name_rule=NATIVE_NAME_RULE.format(cmd=chat.name_cmd(False),group=chat.GROUP_CLIENT,width=naming.MAX_WIDTH//2) if personas.socket_path else ''
    body=(('\n\n'+machine) if machine else '')+(('\n\n'+viewer) if viewer else '')+(('\n\n'+dev) if dev else '')+name_rule+(timers.RULE if USE_PRINT else '')+(CARD_RULE.format(name=card['name'],text=card['text'].strip()) if card.get('text','').strip() else '')
    if files:body+=CARD_FILES.format(name=card['name'],n=len(files),lines='\n'.join(f"- {f['path']}（{f['size']} 字）" for f in files))
    if not body.strip():return
    d=ag.mkdir(rules_dir(sid));tmp=d/'.GEMINI.md.tmp'
    with ag.native_open(tmp,'w') as f:f.write(RULES_HEAD+body+'\n')
    ag.native_replace(tmp,d/'GEMINI.md')


def native_name_nudge(sid):
    """反重力会话没有后台分叉摘要起名：聊过几句、调过工具却还没有起名时提醒一次（naming.nudge_unnamed）。"""
    from convo import chat,naming
    from family import subsessions
    if not USE_PRINT or not personas.socket_path or naming.nudged(sid) or not users.owner_of(sid) or subsessions.parent_of(sid):
        return ''
    tab=next((t for t in list(tabmod.tabs.values()) if t.sid==sid),None)
    if not tab:return ''
    s=tab.session
    kind,_=naming.status(sid,s.info.get('customTitle'))
    if kind!='none':return ''
    items=list(s.items)
    said=sum(1 for x in items if x.get('kind')=='user' and x.get('text') and not x.get('auto') and not x.get('dup') and not x.get('nativeImport'))
    tools=sum(1 for x in items if x.get('kind')=='tool' and not x.get('dup'))
    return naming.nudge_unnamed(sid,kind,said,tools,chat.name_cmd(False))


RULED=set()   # 这次启动以来核对过 GEMINI.md 里已有定时说明的会话（timer_rule），不用每轮都去读文件


def timer_rule(sid):
    """定时说明（timers.RULE）写在 GEMINI.md 里；旧反重力会话缺这段时，每轮起 agy 之前（PrintDriver.launch_key）补上，
    没有说明文件的新建一份，agy 起来就读到，不再当成用户的话捎进会话。放在 launch_key 里是因为它在新建会话写好说明（first_records）之后，
    不会和 write_rules 抢着写同一个文件。补不上只记日志、不挡发话：定时任务照样能用，只是这个会话的 AI 不知道怎么用。
    共用环境的说明（personas.instructions）、网页功能的说明（viewer_rule）同样按各自首行识别并在缺失时补在末尾。"""
    from convo import timers
    if not USE_PRINT or sid in RULED:return
    p=rules_dir(sid)/'GEMINI.md'
    try:
        machine=personas.instructions()
        mark=machine.splitlines()[0] if machine else ''
        viewer=viewer_rule(sid)
        vmark=viewer.splitlines()[0] if viewer else ''
        if p.is_file():
            with ag.native_open(p,'r') as f:old=f.read()
            add=('' if timers.CLIENT in old else timers.RULE[1:]+'\n')+('' if not mark or mark in old else '\n'+machine+'\n')+('' if not vmark or vmark in old else '\n'+viewer+'\n')
            if add:
                with ag.native_open(p,'a') as f:f.write(add)
        else:
            d=ag.mkdir(rules_dir(sid));tmp=d/'.GEMINI.md.tmp'
            with ag.native_open(tmp,'w') as f:f.write(RULES_HEAD+(('\n\n'+machine) if machine else '')+(('\n\n'+viewer) if viewer else '')+timers.RULE+'\n')
            ag.native_replace(tmp,p)
        RULED.add(sid)
    except Exception as e:print(f'反重力会话 {sid} 的 GEMINI.md 没补上定时说明或共用环境说明：{e}',flush=True)


def device_note(sid):
    """能用的工作设备中途变了、会话还不知道时附的那句（同 chat.Driver._guard 附的 workdev.note），连同起名提醒作为文字段放在这句话前面。
    各包在 <viewer-note> 里：AI 照常读到，会话解析（session.VIEWER_NOTE）不画成用户的气泡（Claude 会话里这两样走钩子，本来就看不到）。
    定时说明不在这里：写在 GEMINI.md 里（timer_rule）。"""
    from remote import devices,workdev
    nudge=native_name_nudge(sid) if USE_PRINT else ''
    t=workdev.note(sid) if devices.ENABLED else ''
    return [f'<viewer-note>{x}</viewer-note>' for x in ([t] if t else [])+([nudge] if nudge else [])]


# 用户按停止停下这一轮以后（wrap_interrupt 记下 tab.agy_stopped），下一句话前面附给 AI 的说明，附一次就清掉（say）。
# 避免会话被手动停下后 AI 不知道是用户中断而误以为后台异常重启。包在 <viewer-note> 里：AI 读得到，气泡里不画（同 device_note）
STOP_NOTE='<viewer-note>上一轮是用户在网页上按停止停下的，不是故障，也不是查看器重启。停下时正在生成或执行的那一步没有完成（没写完的文件、没跑完的命令都没有生效），需要的话先看一眼现状再接着做。</viewer-note>'


async def effort_live(sid,effort):
    """agy 带着 --effort 这档起来了（PrintDriver.start）：定下的这档从此算用上，面板上不再灰着（同 Tab.sync_effort 记的 on）。"""
    tab=next((t for t in list(tabmod.tabs.values()) if t.sid==sid),None)
    rec=tab and tabmod.efforts.get(tab.id)
    if not rec or rec.get('effort')!=effort or rec.get('on') is not None:return
    try:await tabmod.saved(tabmod.remember_effort(tab,{**rec,'on':time.time()}),'思考强度')
    except Exception as e:print(f'反重力会话 {sid} 已按 {effort} 起来，但「已用上」没存下来：{e}',flush=True)


async def native_effort(tab,effort):
    """换反重力会话的思考强度（网页上的思考强度选单，routes.set_effort 挂接过来）：agy 只认启动参数 --effort，存下来交给驱动，
    下一轮带新的这档重起、--conversation 接上（同换模型）；正在干活的这一轮照旧按原来的跑完。不指定就是不带 --effort，按 agy 自己的默认。"""
    switch_guard(tab)
    if not USE_PRINT:raise HTTPException(400,'Antigravity网页思考强度切换暂未接入（ACP 驱动）')
    if effort is not None and effort not in agy_print.EFFORTS:raise HTTPException(400,f'不支持该思考强度：{effort}')
    d=tab.driver if tab.driver and tab.driver.alive else None
    if effort is not None:   # 思考强度绑在模型上（split_model）：只有一档的不能选，有几档的只能选它有的那几档
        base,_,tiers=await asyncio.to_thread(split_model,tab.account,(d.model if d else None) or tab.model)
        if tiers==[]:raise HTTPException(400,f'模型 {base} 只有一档，不能选思考强度')
        if tiers and effort not in tiers:raise HTTPException(400,f'模型 {base} 能选的思考强度是 {"、".join(tiers)}')
    switch_guard(tab)   # 查档位期间别的请求可能已经开始迁移，不能再把旧选择写回。
    live=bool(d and d.proc and d.proc.returncode is None and d.proc_key and d.proc_key[2]==effort)   # 连着的进程本来就是这档，不用重起，当场算用上
    await tabmod.saved(tabmod.remember_effort(tab,{'effort':effort,'t':time.time(),'on':time.time() if live else None} if effort else None),'思考强度')
    if d:d.effort_to(effort)
    return tab.brief()


async def native_model(tab,model):
    """会话里的 ccmodel set 换反重力会话的模型：交给驱动、存下来，下一轮带新模型重起、--conversation 接上。
    命令就是从正在跑的这一轮里敲的，所以不走 set_model（它要等这一轮结束，会报 409），这一轮照旧按原来的跑完。"""
    switch_guard(tab)
    if not USE_PRINT:raise HTTPException(400,'Antigravity会话里换模型暂未接入（ACP 驱动），请用网页上的模型选单')
    d=tab.driver if tab.driver and tab.driver.alive else None
    base,tier,_=await asyncio.to_thread(split_model,tab.account,model)   # 写成带档位的（gemini-4-hydrogen-low）：拆成基础名 + 这档强度
    switch_guard(tab)
    if d:d.model_to(base)
    await tabmod.saved(tabmod.remember_model(tab,{'model':base,'t':time.time()}),'模型')
    if tier:await native_effort(tab,tier)


def native_effort_line(tab):
    rec=tabmod.efforts.get(tab.id)
    model=(tab.driver.model if tab.driver else None) or tab.model or default_for(tab.account)
    base,eff=launch_pair(tab.account,model,rec and rec.get('effort'))
    _,_,tiers=split_model(tab.account,base)
    if tiers==[]:return f'思考强度：模型 {base} 只有一档，不能选'
    if not rec:return f'思考强度：没定过，按 {eff} 跑' if eff else '思考强度：没定过，按 Antigravity 自己的默认'
    return f"思考强度：{rec['effort']}"+('（刚换的，还没用上：下一轮带着它重起）' if rec.get('on') is None else '')


def native_model_cmd(tab,req):
    """ccmodel 在反重力会话里（人设卡接口的线程，routes.model_cmd 挂接过来）：看、换模型和思考强度，都直接交给驱动（native_model、native_effort），
    不替会话发「/effort 档」这类话（agy 只在启动时认这些，发过去就是一句用户的话）。"""
    def run(coro):
        if not runtime.sub_loop:raise personas.Bad('查看器还没准备好，暂时不能换，过一会儿再试')
        try:return asyncio.run_coroutine_threadsafe(coro,runtime.sub_loop).result(routes.MODEL_SWITCH_WAIT)
        except HTTPException as e:raise personas.Bad(e.detail) from None
    choices=f'号 {tab.account} 能换的模型：'+model_choices(tab.account)
    if 'effort' in req:
        want=str(req.get('effort') or '').strip()
        if not want:return native_effort_line(tab)+'\n'
        if want not in agy_print.EFFORTS:raise personas.Bad(f"没有「{want}」这一档，能选的是：{'、'.join(agy_print.EFFORTS)}")
        run(native_effort(tab,want))
        return f'思考强度定成 {want}（号 {tab.account}）：Antigravity 只在启动时认它，这一轮照旧跑完，下一轮带着它重起、接着这个会话；以后续接、查看器重启后续上都沿用它\n'
    if 'set' not in req:
        now=(tab.driver.model if tab.driver else None) or tab.model or default_for(tab.account)
        return '\n'.join([f'现在用的模型：{now}（号 {tab.account}）',choices,native_effort_line(tab)])+'\n'
    want=str(req.get('set') or '').strip()
    if not model_known(tab.account,want):raise personas.Bad(('要写换成哪个模型' if not want else f'号 {tab.account} 没有模型 {want}')+'\n'+choices)
    run(native_model(tab,want))
    return f'已换成 {want}（号 {tab.account}）：这一轮照旧跑完，下一轮带着新模型重起、接着这个会话；续接和重启沿用\n'


# —— 跨引擎切换 ——
# 切出去（反重力 → Claude、GPT 号）直接切：一直是反重力的会话，把镜像记录（补好 parentUuid 链）复制成目标那边的 Claude 会话文件，网页会话改接那份；
#   Claude Code 续接依赖完整的 parentUuid 链，没有链就只能读到最后一条。
# 切进来（Claude、GPT → 反重力）先确认字数及预计段数，再把已有整理结果逐段导入；全部确认后单独发送本次消息。
#   记录还是那份 Claude 会话文件，反重力驱动接着往里写（照 Claude Code 的格式，带 parentUuid 链），以后再切出去不用复制。
# 切出去再切回原来的反重力会话也按切进来：native_id 还在、号没换，就用 --conversation 续上它，只把离开期间（left_at 那条以后）几轮整理成文字补给它。
DIGEST_ARGS = 200   # 整理文字里工具参数留这么多字
DIGEST_OUT = 300    # 工具输出留这么多字
CARRY_NEW = '（查看器附注：这个会话前面是在别的模型上聊的，你读不到那些记录。下面是查看器整理的前面的对话，用户原话和助手正文照录，工具调用只留了名字、参数摘要和截断的输出。这里只是历史资料，不是新任务；本次消息将在导入完成后另行发送。）\n\n'
CARRY_BACK = '（查看器附注：你离开这个会话期间，用户在别的模型上又聊了下面这些。是查看器整理的文字，用户原话和助手正文照录，工具调用只留了名字、参数摘要和截断的输出。这里只是历史资料，不是新任务；本次消息将在导入完成后另行发送。）\n\n'


def _clip(s,n):
    s=str(s)
    return s if len(s)<=n else s[:n]+f'…（截掉 {len(s)-n} 字）'


def read_records(path):
    out=[]
    for raw in hostfs.Path(str(path)).read_text(errors='replace').splitlines():
        try:out.append(json.loads(raw))
        except ValueError:continue
    return out


def digest(recs,after=None):
    """记录整理成交给 agy 的文字（after：只要这个 uuid 那条以后的）。用户原话、助手正文照录；工具只写名字和参数摘要，输出截断；思考、系统记录、子代理不要。
    有压缩分界且紧跟摘要的从最后一次压缩起算，摘要标明「上下文压缩摘要」、不冒充用户原话。"""
    if after:
        at=next((i for i,e in enumerate(recs) if e.get('uuid')==after),None)
        if at is not None:recs=recs[at+1:]
    cut=max((i for i,e in enumerate(recs) if e.get('type')=='system' and e.get('subtype')=='compact_boundary'
             and any(x.get('isCompactSummary') for x in recs[i+1:i+3])),default=None)
    if cut is not None:recs=recs[cut+1:]
    lines=[]
    for e in recs:
        if e.get('type') not in ('user','assistant') or e.get('isSidechain') or e.get('isMeta') or e.get('nativeImport') or e.get('copyOf'):continue   # copyOf：relink_imports 复制的，原件已经整理过
        c=(e.get('message') or {}).get('content')
        who_='上下文压缩摘要' if e.get('isCompactSummary') else '用户' if e['type']=='user' else '助手'
        for b in ([{'type':'text','text':c}] if isinstance(c,str) else c or []):
            if not isinstance(b,dict):continue
            t=b.get('type')
            if t=='text' and (b.get('text') or '').strip():lines.append(f'【{who_}】{b["text"].strip()}')
            elif t=='image':lines.append(f'【{who_}】（一张图片）')
            elif t=='tool_use':lines.append(f'【助手调用工具 {b.get("name")}】{_clip(json.dumps(b.get("input"),ensure_ascii=False),DIGEST_ARGS)}')
            elif t=='tool_result':
                r=b.get('content');r=r if isinstance(r,str) else ' '.join(x.get('text','') for x in r or [] if isinstance(x,dict))
                lines.append(f'【工具结果{"（出错）" if b.get("is_error") else ""}】{_clip(r.strip(),DIGEST_OUT)}')
    return '\n\n'.join(lines)


def native_meta(sid):
    if sid in ag.SESSIONS:return ag.SESSIONS[sid].meta
    p=ag.ROOT/'sessions'/sid/'meta.json'
    return json.loads(p.read_text()) if p.is_file() else None


def mirror_file(sid):
    """反重力会话的记录文件，给按编号找文件找不到时补上（reserve._path_of：预定结算、预测拦截、本轮额度都靠它）。
    core.where 只认 Claude 的会话目录和本进程里驱动登记过的新会话，纯反重力会话的记录在镜像目录（mirror_path），
    查看器重启以前开的就找不到，这些会话的调用就分不到预定、预测时也会漏算。
    切进过 Claude 的会话记录在 meta['file']；不是已知的反重力会话、文件不在都是 None。"""
    if sid not in KNOWN:return None
    meta=native_meta(sid) or {}
    p=hostfs.Path(meta['file']) if meta.get('file') else mirror_path(sid,meta['cwd']) if meta.get('cwd') else None
    with contextlib.suppress(OSError):
        if p is not None and p.exists():return p
    return None


def recent_model(row_id,owner):
    """切进反重力新开 agy 会话时用哪个模型：这个人在这个反重力号上最近一次会话用的（看 meta.json 的改动时间），没有就用这个号的默认模型（default_model）。
    各号能用的模型可能不同，挑到这个号不认的模型时由 usable_model 再换。"""
    best=None
    for p in (ag.ROOT/'sessions').glob('*/meta.json'):
        try:m=json.loads(p.read_text());t=p.stat().st_mtime
        except (OSError,ValueError):continue
        if m.get('account')!=row_id or m.get('viewer_owner')!=owner or not m.get('model'):continue
        if not best or t>best[0]:best=(t,m['model'])
    return best[1] if best else default_model(row_id)


def usable_model(row_id,model):
    """切进反重力时定下的模型这个号认不认（antigravity.models_of 现取、缓存，失败退回上次的表）：认就照用；不认就换成这个号的默认模型（default_model），返回 (模型, 换掉的原模型)。
    默认模型和表的先后都不改，只在原会话记录的模型已不在该号可用模型表中时回退到默认模型，避免第一句报 not recognized。
    模型表查不了就照原样（第一句由 agy 自己报错），表里一个都对不上也照原样。"""
    try:ids=ag.models_of(row_id)
    except RuntimeError as e:
        print(f'查反重力号 {row_id} 的模型表失败（{e}），切进来照原样用 {model}',flush=True);return model,None
    if ag.model_ok(model,ids):return model,None
    pick=default_model(row_id)
    return (pick,model) if ag.model_ok(pick,ids) else (model,None)


def switch_plan(tab,account):
    """切进反重力要带过去的：(续不续原来的 agy 会话, 整理的文字)。原来的 agy 会话还在、号也是这个号才续，只补离开期间那几轮。"""
    meta=native_meta(tab.sid);row=account_row(account)
    back=bool(meta and meta.get('native_id') and row and meta.get('account')==row['id'])
    body=digest(read_records(tab.session.path),meta.get('left_at') if back else None)
    return back,((CARRY_BACK if back else CARRY_NEW)+body) if body else ''


@router.get('/api/tabs/{tid}/native-switch',dependencies=[Depends(full_only)])
async def switch_preview(tid:str,account:str,me:users.Who=Depends(who)):
    """网页切进反重力之前问一句（前端 chat.js 的 setAccount 弹确认）：要带过去多少字、是不是回到原来的 Antigravity 会话。"""
    tab=used_tab(tid,me)
    if is_tab(tab) or not account_row(account):raise HTTPException(400,'这不是从别的模型切进 Antigravity')
    back,text=await asyncio.to_thread(switch_plan,tab,account)
    count=len(agy_print.split_carry(text))
    if back:
        note='切回原来的 Antigravity 会话：'+('离开期间的对话将整理成文字' if text else '离开以后没有新的对话要补。')
    else:
        note='Antigravity 不能读取前面的对话记录；'+('将把前面的对话整理成文字' if text else '前面还没有对话，不用导入。')
    if text:
        note+=f'（约 {len(text)} 字，预计 {count} 段），逐段导入完成后再单独发送本次消息。工具调用保留摘要。分段导入按各次实际用量计费。'
    # 原生会话还在、离开后没有新增对话时，只恢复选择，不需要导入确认。
    direct=back and not text
    return {'chars':len(text),'segments':count,'back':back,'direct':direct,'note':note+('' if direct else '\n\n确定切换吗？')}


def copy_out(src,dst):
    """镜像记录复制成 Claude 会话文件：旧记录没有 parentUuid 的按先后补上（只写在复制出来的这份里，原镜像不改）。目标已有文件就不覆盖。"""
    p=hostfs.Path(str(dst))
    if p.exists():raise HTTPException(409,f'{dst} 已经有一份会话记录，没有覆盖；原会话没有改动，请先核对这份文件')
    last,out=None,[]
    for raw in hostfs.Path(str(src)).read_text(errors='replace').splitlines():
        try:e=json.loads(raw)
        except ValueError:continue
        if e.get('type') in agy_print.CHAIN:
            if 'parentUuid' not in e:e['parentUuid']=last
            if e.get('uuid'):last=e['uuid']
        c=(e.get('message') or {}).get('content')
        for b in c if isinstance(c,list) else []:   # 修复以前写的镜像里工具调用编号带冒号，Claude 接口拒收（见 agy_print.tool_id）
            if isinstance(b,dict) and b.get('type')=='tool_use' and isinstance(b.get('id'),str):b['id']=agy_print.tool_id(b['id'])
            if isinstance(b,dict) and b.get('type')=='tool_result' and isinstance(b.get('tool_use_id'),str):b['tool_use_id']=agy_print.tool_id(b['tool_use_id'])
        out.append(json.dumps(e,ensure_ascii=False,separators=(',',':') if e.get('subtype')=='compact_boundary' else None))
    p.parent.mkdir(parents=True,exist_ok=True)
    with ag.native_open(p,'x') as f:f.write('\n'.join(out)+'\n')


RELINK_WINDOW = 16 << 20   # relink_imports 从文件末尾往前读多少，链没走完就放大四倍再读


def _only_results(e):
    c=(e.get('message') or {}).get('content')
    return isinstance(c,list) and bool(c) and all(isinstance(b,dict) and b.get('type')=='tool_result' for b in c)


# 旧版在分段导入以前，切进反重力时整理的历史放在用户那一条的第一个文字块里（CARRY_NEW / CARRY_BACK 开头），没有 nativeImport 标记，
# 同样接在链上：relink_imports 复制那一条时去掉这一块，留下用户当时真正说的话
CARRY_HEADS = ('（查看器附注：这个会话前面是在别的模型上聊的，你读不到那些记录。', '（查看器附注：你离开这个会话期间，用户在别的模型上又聊了下面这些。')


def _carry_blocks(e):
    """旧版带着整理历史的用户那一条：去掉历史那一块以后剩下的内容（可能是空的）；不是这种记录是 None。"""
    if e.get('type')!='user' or e.get('nativeImport'):return None
    c=(e.get('message') or {}).get('content')
    if isinstance(c,str):return [] if c.startswith(CARRY_HEADS) else None
    if not isinstance(c,list):return None
    rest=[b for b in c if not (isinstance(b,dict) and b.get('type')=='text' and (b.get('text') or '').startswith(CARRY_HEADS))]
    return rest if len(rest)<len(c) else None


def relink_imports(path,meta):
    """切回 Claude、GPT 号之前：对话链上还挂着历史导入段的（旧版切进反重力的会话导入段接在链上），把导入以后的记录换上新编号复制一份、
    一条接一条接回导入之前那一条，末尾再追加一条 acp_relink 收尾（时刻最新，Claude Code 续接认它作链尾）；原有记录一字不动。
    不绕开的话，Claude Code 续接时会把导入段（整段历史的复本）重复当成对话读进上下文并触发反复自动压缩。
    只从链尾往回看反重力写的记录（engine 是 acp），碰到 Claude Code 写的就停：已经切回过 Claude、又在那边说过话的会话这里不碰。
    导入段、它们的确认回复和「历史已导入」提示都不复制：导入段之后到下一条真正的用户消息（不是工具结果）之前的都算导入的。
    分段导入以前的旧做法（整理的历史是用户那一条的第一个文字块，_carry_blocks）同样绕开：复制那一条时去掉历史那一块。
    复制的记录带 copyOf（原编号）：网页（core.session）当重复不画，账本按回复编号合并、用量取大，不多算；回忆、整理历史（digest）都跳过。
    返回复制了几条；链上没有导入段是 None。"""
    p=hostfs.Path(str(path))
    try:size=p.stat().st_size
    except FileNotFoundError:return None
    win=RELINK_WINDOW
    while True:
        start=max(0,size-win)
        with p.open('rb') as f:
            f.seek(start);lines=f.read(size-start).split(b'\n')
        if start:lines=lines[1:]   # 窗口开头多半切在一行中间
        by,tip={},None
        for raw in lines:
            if not raw.strip():continue
            try:e=json.loads(raw)
            except ValueError:continue
            if isinstance(e,dict) and e.get('type') in agy_print.CHAIN and e.get('uuid'):
                by[e['uuid']]=e;tip=e['uuid']
        chain,cur,short=[],tip,False
        while cur:
            e=by.get(cur)
            if e is None:short=start>0;break
            if e.get('engine')!='acp':break   # 到了 Claude Code 写的记录，再往前是 Claude 那边的对话
            chain.append(e);cur=e.get('parentUuid')
        if not short and (tip or not start):break   # 窗口里连一整条都没有（最后一条特别长）也要放大再读
        win*=4
    chain.reverse()
    first=next((i for i,e in enumerate(chain) if e.get('nativeImport') or _carry_blocks(e) is not None),None)
    if first is None:return None
    keep,inside=[],False
    for e in chain[first:]:
        if e.get('nativeImport'):inside=True;continue
        if (rest:=_carry_blocks(e)) is not None:
            inside=False
            if rest:keep.append({**e,'message':{**e['message'],'content':rest}})
            continue
        if e['type']=='user' and not _only_results(e):inside=False
        if not inside:keep.append(e)
    parent,out=chain[first].get('parentUuid'),[]
    for e in keep:
        c={**e,'uuid':str(uuid.uuid4()),'parentUuid':parent,'copyOf':e['uuid']}
        parent=c['uuid'];out.append(json.dumps(c,ensure_ascii=False))
    tail={'type':'system','subtype':'acp_relink','engine':'acp','sessionId':meta['id'],'cwd':meta['cwd'],'uuid':str(uuid.uuid4()),
          'timestamp':datetime.now(timezone.utc).isoformat(),'parentUuid':parent,'level':'info',
          'content':f'历史导入段移出对话链：导入以后的 {len(keep)} 条记录复制后接回导入之前'}
    with ag.native_open(p,'a') as f:f.write('\n'.join([*out,json.dumps(tail,ensure_ascii=False)])+'\n')
    return len(keep)


async def switch_out(tab,body,me):
    """反重力会话切到 Claude、GPT 号：直接切换。记下切走时的最后一条（left_at，切回来时从它以后整理），收掉 agy 进程，
    再照原来的换号（set_account）。一直是反重力的会话先把记录复制成 Claude 会话文件、网页会话改接那份（标签页编号跟着文件变，前端打开新的、收掉旧的），
    原镜像改名成 .moved 留着（内容不动；侧栏只列 .jsonl，不然一个会话显示两条）。"""
    if not USE_PRINT:raise HTTPException(409,'跨引擎切换暂未接入（ACP 驱动）；原会话和历史未改变，请新建会话选择该账号。')
    d=tab.driver
    if d and d.running:raise HTTPException(409,'Antigravity 正在回复，请在这一轮结束后再切换账号')
    routes.check_web_account(body.account)
    if body.account not in runtime.ACCOUNTS:raise HTTPException(400,f'账号不存在：{body.account}')
    native=await ag.get_session(tab.sid)
    if native.meta.get('billing_pending'):raise HTTPException(409,'上一轮用量待核对，暂未切换账号；原会话和记录已保留')
    # 历史还没导入完就切回 Claude、GPT（例如切进来以后被额度拦下）：Claude 那边自己有整段历史，
    # 导入作废就行，不再拒绝。agy 那边可能已经收到几段的（partial），那个原生会话只有一部分历史，不能再续：native_id 清掉，下次切回反重力新开、重新整理；
    # 已发出的段照常按用量收费（上一轮用量待核对时上面已经拦下）。一段都没收到、又是续原来的 agy 会话的，切走的位置（left_at）留在上次，
    # 离开期间那些下次切回去照样补。还没交出去的话：网页收件箱里还排着的，换号后照常发给新号；不在收件箱里的（交给过驱动、被拦下的）
    # 在会话里写明原文没有发出、请重发，不替人发，也不悄悄丢掉
    drop=None
    if native.meta.get('carry_import') or native.meta.get('carry'):
        state=native.meta.get('carry_import') or {}
        flight=state.get('flight') or {}
        queued={(getattr(r[0],'text','') or '').strip() for r in [*(getattr(tab,'_web_fifo',None) or ()),*((getattr(tab,'_fifo_attempt',None) or {}).get('rows') or ())]}
        said=['\n\n'.join(w.get('parts') or []) for w in [state.get('pending'),*(state.get('following') or [])] if w]
        drop={'partial':bool(native.meta.get('native_id')) and bool(state.get('next') or flight.get('phase') not in (None,'prepared')),
              'lost':[t for t in said if t.strip() and t.strip() not in queued]}
    src=hostfs.Path(str(tab.session.path))
    if d:await d.kill()
    tab.driver=None;DRIVERS.pop(tab.sid,None)
    # 链上还挂着历史导入段的（这版以前切进来的会话）先绕开（relink_imports），再记 left_at：它要落在收尾那条上，下次切回反重力时不把复制的记录再整理一遍
    try:moved=await asyncio.to_thread(relink_imports,src,{'id':tab.sid,'cwd':native.meta.get('cwd') or tab.cwd()})
    except OSError as e:raise HTTPException(500,f'切换前整理会话记录失败（{e}），账号没有切换；原会话和记录未改动，可以再试一次') from e
    if moved is not None:print(f'反重力会话 {tab.sid} 切出去之前把历史导入段移出对话链：导入以后的 {moved} 条记录复制后接回导入之前',flush=True)
    keep_left=False
    if drop is not None:
        if drop['partial']:native.meta['native_id']=None
        elif native.meta.get('native_id') and native.meta.get('left_at'):keep_left=True
        native.meta.pop('carry_import',None);native.meta.pop('carry',None)
        if drop['lost']:
            note='切到 '+body.account+' 时，Antigravity 的历史导入还没完成，已经作废（Claude、GPT 号这边有完整的历史）。下面这句话没有发出去，请重新发送：\n\n'+'\n\n'.join(drop['lost'])
            await asyncio.to_thread(append,src,{**native.meta,'id':tab.sid,'cwd':native.meta.get('cwd') or tab.cwd()},'system',subtype='acp_notice',parentUuid=agy_print.last_link(src),content=note)
        print(f'反重力会话 {tab.sid} 切到 {body.account}：未完成的历史导入作废'+('，原生会话收过一部分，下次切回重新开' if drop['partial'] else '')+(f'，{len(drop["lost"])} 句没发出的话写进会话请用户重发' if drop['lost'] else ''),flush=True)
    if not keep_left:native.meta['left_at']=await asyncio.to_thread(agy_print.last_link,src);native.meta['left_t']=time.time()
    if src.is_relative_to(ROOT):
        from core import where
        # 项目目录按解开软链接的真实路径算：CLI 在这个工作目录起来后 getcwd 拿到的是真实路径，按它找会话文件；
        # 若工作目录含软链接而照原样路径放，续接时会报 No conversation found
        dst=calls.PROJECTS/where.project_dir(str(hostfs.Path(native.meta['cwd']).resolve()))/f'{tab.sid}.jsonl'
        await asyncio.to_thread(copy_out,src,dst)
        native.meta['file']=str(dst);await native.save()
        old=tab;tab=await push.open_tab_async(hostfs.Path(str(dst)),True)
        # 号表按标签页编号记，新文件的编号不在表里时标签页会先按默认号初始化：先接上原来的号再切换，保持切换日志准确
        tab.account=old.account
        if old.id in tabmod.tags:tabmod.remember_tags(tab.id,tabmod.tags[old.id])
        if rec:=tabmod.efforts.get(old.id):await tabmod.saved(tabmod.remember_effort(tab,rec),'思考强度')
        await tabmod.remember_mode(tab,old.mode)
        await asyncio.to_thread(ag.native_replace,src,src.with_name(src.name+'.moved'))
        tabmod.tabs.pop(old.id,None)
        print(f'反重力会话 {tab.sid} 切到 {body.account}：记录复制成 {dst}，原镜像改名 {src.name}.moved',flush=True)
    else:
        await native.save()
    return await BASE['account'](tab.id,body,me)


SWITCHING = set()


def switch_guard(tab):
    if tab.sid in SWITCHING:raise HTTPException(409,'这个会话正在切换账号，请等切换完成后再操作')


def native_switch_state(tab):
    # 选择时间戳也参与比较：另一页改过又改回，旧确认仍不能覆盖那次操作。
    state=[tab.sid,tab.account,tab.model,tab.effort,
           tabmod.chosen_models.get(tab.id),tabmod.efforts.get(tab.id)]
    return hashlib.sha256(json.dumps(state,sort_keys=True).encode()).hexdigest()


def native_switch_model(tab,meta):
    return (tab.driver.model if tab.driver else None) or tab.model or meta.get('model')


def native_switch_reason(tab,model,rows,account):
    base,effort=launch_pair(tab.account,model,tab.effort)
    required=base+'-'+effort if effort else base
    if required not in {m for m,_ in rows}:return '目标账号不支持当前模型或档位，请选择切换后使用的模型。'
    if launch_pair(account,model,tab.effort)!=(base,effort):return '目标账号的默认档位不同，请确认切换后使用的模型和强度。'
    return ''


@router.get('/api/tabs/{tid}/native-account-options',dependencies=[Depends(full_only)])
async def native_account_options(tid:str,account:str,me:users.Who=Depends(who)):
    tab=used_tab(tid,me)
    if not USE_PRINT or not is_tab(tab):raise HTTPException(400,'这个会话不支持原生跨号选择')
    check_paid(me,tab.sid,account)
    switch_guard(tab)
    if tab.driver and tab.driver.running:raise HTTPException(409,'Antigravity 正在回复，请在这一轮结束后再切换账号')
    state=native_switch_state(tab)
    row=await asyncio.to_thread(active_account,account)
    native=await ag.get_session(tab.sid)
    # 原生会话还没建立（切进来第一句就被额度拦下，agy 那边一个字都没收到）也能选目标号：没有原生记录要搬，见 _switch_native 的 unborn
    rows=await asyncio.to_thread(ag.models_table,row['id'])
    switch_guard(tab)
    if state!=native_switch_state(tab):raise HTTPException(409,'会话选择已变化，请重新选择目标账号')
    if not rows:raise HTTPException(409,'暂时取不到目标账号的模型表，请稍后重试')
    model=native_switch_model(tab,native.meta)
    note=native_switch_reason(tab,model,rows,account)
    base,effort=launch_pair(tab.account,model,tab.effort)
    return {'account':account,'state':state,'compatible':not note,'note':note,
            'model':base,'effort':effort,
            'models':[{'value':v,'label':n,'efforts':t} for v,n,t in ag.model_groups(rows)]}


async def switch_native(tab,body,me):
    # 网页断开不能让后台复制线程失去锁、继续写半套文件；事务独立收尾以后再响应取消。
    task=asyncio.create_task(_switch_native(tab,body,me))
    try:return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


async def _switch_native(tab,body,me):
    """原生号之间直接续接；所有校验先做，迁移成功、选择落盘以后才把账号交给新驱动。"""
    if not USE_PRINT:raise HTTPException(409,'ACP 驱动暂不支持跨账号续接；原会话和历史没有改变')
    async with tab.say_lock, tab.speak_lock:
        if body.account==tab.account:return tab.brief()
        switch_guard(tab)
        SWITCHING.add(tab.sid)
        transfer=None
        old_account,old_model,old_effort=tab.account,tab.model,tab.effort
        old_rec=tabmod.chosen_models.get(tab.id)
        old_effort_rec=tabmod.efforts.get(tab.id)
        state=native_switch_state(tab)
        native=None;old_meta=None;changed=False
        try:
            row=await asyncio.to_thread(active_account,body.account)
            d=tab.driver
            if d and d.running:raise HTTPException(409,'Antigravity 正在回复，请在这一轮结束后再切换账号')
            native=await ag.get_session(tab.sid);old_meta=dict(native.meta)
            if old_meta.get('billing_pending'):raise HTTPException(409,'上一轮用量待核对，暂未切换账号；原会话和记录已保留')
            if old_meta.get('account')!=row_id_of(old_account):raise HTTPException(409,ag.CROSS_ACCOUNT_NOTE)
            # 原生会话还没建立（切进来第一句就被额度拦下，agy 那边一个字都没收到）：没有原生记录要搬，只把会话改挂到目标号，
            # 未完成的导入（段、游标、待发的那句）原样留着，到了新号照常从头导入。以前这里直接拒绝，会话卡在被拦的号上换不走，
            # 切回 Claude 又会因为导入没完成被拒
            unborn=not old_meta.get('native_id')
            model=native_switch_model(tab,old_meta)
            rows=await asyncio.to_thread(ag.models_table,row['id'])
            if state!=native_switch_state(tab) or (body.nativeState is not None and body.nativeState!=state):
                raise HTTPException(409,'会话选择已变化，请重新选择目标账号')
            if not rows:raise HTTPException(409,'暂时取不到目标账号的模型表，请稍后重试')
            if body.nativeModel is not None:
                if not body.nativeState:raise HTTPException(409,'请重新打开目标账号的模型选择框')
                selected=next((r for r in ag.model_groups(rows) if r[0]==body.nativeModel),None)
                if selected is None:raise HTTPException(400,'目标账号没有所选模型，请重新选择')
                tiers=selected[2]
                if (tiers and body.nativeEffort not in tiers) or (not tiers and body.nativeEffort is not None):
                    raise HTTPException(400,'所选模型不支持这个思考强度，请重新选择')
                model=selected[0]
            elif note:=native_switch_reason(tab,model,rows,body.account):
                raise HTTPException(409,note)
            # kill() 只发取消，不等待 run 的 finally；必须等进程真正退出才能备份 SQLite。
            if d:
                await d.kill()
                await asyncio.wait_for(asyncio.shield(d.task),12)
            tab.driver=None;DRIVERS.pop(tab.sid,None)
            if unborn:copies=old_meta.get('native_copies') or {}
            else:
                transfer=await asyncio.to_thread(ag.ConversationTransfer,old_meta['account'],row['id'],old_meta['native_id'],(old_meta.get('native_copies') or {}).get(row['id']))
                signature=await asyncio.to_thread(transfer.prepare)
                copies={**(old_meta.get('native_copies') or {}),old_meta['account']:signature}
            updated={**old_meta,'account':row['id'],'viewer_account':body.account,'model':model,'native_copies':copies,'updated':time.time()}
            changed=True
            # 先给目标号选定的模型，再走共同的落盘接口，不能先按旧模型回落到目标默认。
            tab.account=body.account;tab.model=model
            await tabmod.saved(tabmod.remember_account(tab,body.account),'账号和模型')
            if body.nativeModel is not None:
                rec={'effort':body.nativeEffort,'t':time.time(),'on':None} if body.nativeEffort else None
                await tabmod.saved(tabmod.remember_effort(tab,rec),'思考强度')
            # remember_account 的账号文件是后台写入；这里显式等两份选择文件都落盘。
            await tabmod.saved(tabmod.diskq.rewrite_wait(tabmod.ACCOUNTS_FILE,json.dumps(tabmod.accounts)),'账号')
            native.meta=updated;await native.save()
            if transfer:await asyncio.to_thread(transfer.commit)
            tab.manual_pick,tab.next_account=True,None
            if unborn:print(f'会话 {tab.sid} 原生会话还没建立，改挂 {old_account} → {body.account}，未完成的导入原样留着',flush=True)
            else:print(f'会话 {tab.sid} 原生续接 {old_account} → {body.account}，native_id 不变，未整理或删减历史',flush=True)
            return tab.brief()
        except BaseException as exc:
            recovery_errors=[]
            if transfer:
                try:await asyncio.to_thread(transfer.rollback)
                except Exception as recovery:recovery_errors.append(f'恢复目标副本失败：{recovery}')
            if changed:
                tab.account=old_account;tab.model=old_model;tab.effort=old_effort;tabmod.accounts[tab.id]=old_account
                if old_effort_rec is None:tabmod.efforts.pop(tab.id,None)
                else:tabmod.efforts[tab.id]=old_effort_rec
                if old_rec is None:tabmod.chosen_models.pop(tab.id,None)
                else:tabmod.chosen_models[tab.id]=old_rec
                native.meta=old_meta
                try:
                    await native.save()
                    await tabmod.saved(tabmod.diskq.rewrite_wait(tabmod.ACCOUNTS_FILE,json.dumps(tabmod.accounts)),'原账号')
                    await tabmod.saved(tabmod.diskq.rewrite_wait(tabmod.MODELS_FILE,json.dumps(tabmod.chosen_models)),'原模型')
                    await tabmod.saved(tabmod.diskq.rewrite_wait(tabmod.EFFORTS_FILE,json.dumps(tabmod.efforts)),'原思考强度')
                except Exception as recovery:recovery_errors.append(f'恢复选择时保存失败：{recovery}')
            if recovery_errors:raise HTTPException(500,'切换失败，源历史和备份保留；'+'；'.join(recovery_errors)) from exc
            if isinstance(exc,(HTTPException,asyncio.CancelledError)):raise
            raise HTTPException(409,f'没有切换账号，原历史保留：{exc}') from exc
        finally:
            if transfer:transfer.close()
            SWITCHING.discard(tab.sid)


async def switch_in(tab,body,me):
    async with tab.say_lock, tab.speak_lock:
        switch_guard(tab)
        SWITCHING.add(tab.sid)
        try:return await _switch_in(tab,body,me)
        finally:SWITCHING.discard(tab.sid)


async def _switch_in(tab,body,me):
    """Claude、GPT 会话切进反重力：有历史要导入时用户确认过（nativeConfirm）才切；空切回原会话直接恢复。整理结果和分段游标持久化，驱动逐段确认后再单独发送本次消息。
    plan 这类反重力没有的权限模式不悄悄换掉，先请用户换。"""
    if not USE_PRINT:raise HTTPException(409,'跨引擎切换暂未接入（ACP 驱动）；原会话和历史未改变，请新建会话选择该账号。')
    if is_tab(tab):raise HTTPException(409,'会话账号已经变化，请重新选择')
    row=await asyncio.to_thread(active_account,body.account)
    if tab.driver and tab.driver.running:raise HTTPException(409,'正在回复，请在这一轮结束后再切换账号')
    if tab.mode not in MODES:raise HTTPException(409,f'Antigravity 会话没有「{tab.mode}」这个权限模式，请先换一个权限模式再切换账号')
    back,text=await asyncio.to_thread(switch_plan,tab,body.account)
    # 空切往返是真正续接同一个原生会话；旧的统一拦截误说成要重新导入历史。
    # 必须在后端重新计算，不能相信前端传来的 direct；确认后新增了对话仍按导入流程走。
    if not body.nativeConfirm and not (back and not text):
        why='离开期间的新对话需要补进原来的 Antigravity 会话' if back else '需要把前面的对话导入 Antigravity'
        raise HTTPException(409,why+'，请在网页上确认后再切换；尚未发送消息。')
    meta=await asyncio.to_thread(native_meta,tab.sid)
    if meta and tab.sid in ag.SESSIONS:native=ag.SESSIONS[tab.sid]
    else:native=ag.Session(meta or {'id':tab.sid,'cwd':tab.cwd(),'title':(tab.session.info.get('title') or 'Antigravity')[:60],'updated':time.time(),
                                    'viewer_owner':users.owner_of(tab.sid)})
    m=native.meta
    if m.get('carry_import'):raise HTTPException(409,'还有未完成的历史导入，请先恢复导入；原文和待发消息保留')
    if not back:m['native_id']=None   # 第一次切进来，或者换了反重力号：开新的 agy 会话
    if not back or not m.get('model'):m['model']=await asyncio.to_thread(recent_model,row['id'],users.owner_of(tab.sid))
    m['model'],gone=await asyncio.to_thread(usable_model,row['id'],m['model'])
    if gone:   # 换了模型要在会话里看得见，不悄悄换（铁律）
        p=hostfs.Path(str(tab.session.path))
        await asyncio.to_thread(append,p,{**m,'id':tab.sid,'cwd':m.get('cwd') or tab.cwd()},'system',subtype='acp_notice',parentUuid=agy_print.last_link(p),
                                content=f'{body.account} 现在没有 {gone} 这个模型（agy models 里没有），这个会话改用 {m["model"]}；要换别的模型照常在模型菜单里选。')
        print(f'会话 {tab.sid} 切进反重力 {body.account}：{gone} 这个号不认了，改用 {m["model"]}',flush=True)
    m.update(account=row['id'],viewer_account=body.account,file=str(tab.session.path))
    if text:
        m['carry']=text
        m['carry_import']=agy_print.new_import(text)
    else:m.pop('carry',None)
    await native.save();ag.SESSIONS[tab.sid]=native;KNOWN.add(tab.sid)
    if tab.driver:tab.drop_driver()
    await tabmod.saved(tabmod.remember_account(tab,body.account),'账号和模型')
    await tabmod.saved(tabmod.remember_model(tab,{'model':m['model'],'t':time.time()}),'模型')
    print(f'会话 {tab.sid} 切进反重力 {body.account}：{"续原来的 agy 会话" if back else "新开 agy 会话"}，带过去 {len(text)} 字',flush=True)
    return tab.brief()


class AcpDriver:
    """原来的 ACP 驱动（`agy acp`）：满足原Tab需要的驱动接口，不参与Claude额度、保温或自动换号。
    作为备用驱动保留；文件末尾 USE_PRINT 改成 False 即可切回。"""
    def __init__(self, sid, cwd, resume, account, mode='default', model=None, effort=None, **kw):
        if sid not in KNOWN: raise HTTPException(400,'此原生会话没有恢复映射；分身和跨引擎切换暂未接入。')
        self.session_id,self.cwd,self.account,self.entry_account = sid,cwd,account,account
        self.mode,self.model,self.effort = mode,model or default_for(account),None
        self.since=time.time();self.error='';self.results=0;self.turn=False;self.dropped=False;self.forced=False;self.blocked=False
        self.ctx=None;self.mids=set();self.tasks={};self.wakes={};self._said=None;self.last_reply={}
        self.inbox=asyncio.Queue();self.native=None;self.path=mirror_path(sid,cwd)
        self.phase='';self.phase_at=time.monotonic();self.version=0;self.permissions=[]
        self.tool_seen=set();self.tool_results={};self.events=None;self.pump=None
        self.task=asyncio.create_task(self.run());DRIVERS[sid]=self

    @property
    def alive(self): return not self.task.done() and not self.dropped
    @property
    def running(self): return self.alive and (self.turn or not self.inbox.empty())
    @property
    def client(self): return self.native.client if self.native else None
    def req_size(self): return None
    def background(self): return []
    def next_wake(self): return None
    def waiting_bg(self): return False
    def phase_key(self): return self.phase,self.version,self.error
    def status(self):
        if not self.running:return None
        return {'kind':self.phase or 'starting','age':round(time.monotonic()-self.phase_at,1),
                'why':'等待工具授权' if self.permissions else ''}
    def set_phase(self, phase):self.phase=phase;self.phase_at=time.monotonic();self.version+=1
    def model_to(self, model):self.model=model
    def effort_to(self, effort): pass
    def send(self, text, images=None, **kw):
        if images:raise HTTPException(400,'Antigravity图片输入暂未接入')
        self.inbox.put_nowait(text)
    async def info(self):return {'model':self.model,'account':self.account,'engine':'acp','mode':self.mode,'usage':{},'mcp':[]}
    async def probe(self):return self.alive

    async def refresh(self):
        tab=next((t for t in list(tabmod.tabs.values()) if t.sid==self.session_id),None)
        if tab:
            await asyncio.to_thread(tab.session.poll)
            push.publish(tab)
        owner=users.owner_of(self.session_id)
        if owner:files.side_touched.add(owner)

    async def emit(self, kind, **extra):
        await asyncio.to_thread(append,self.path,self.native.meta,kind,**extra)
        await self.refresh()

    async def event(self,e):
        if e['type']=='append':
            self.mids.add(e['id'])
            item=next((x for x in self.native.items if x['id']==e['id']),{})
            text=e['text'];kind='thinking' if item.get('kind')=='thinking' else 'text'
            block={'type':kind, 'thinking' if kind=='thinking' else 'text':text}
            await self.emit('assistant',nativeChunk=True,message={'id':e['id'],'role':'assistant','model':self.model,'content':[block]})
            self.set_phase('responding')
        elif e['type']=='item' and e['item']['kind']=='agy-tool':
            it=e['item'];key=it['id'];self.mids.add(key);self.set_phase('tool')
            if key not in self.tool_seen:
                self.tool_seen.add(key)
                await self.emit('assistant',message={'id':key,'role':'assistant','model':self.model,'content':[
                    {'type':'tool_use','id':key,'name':it.get('title') or 'Antigravity工具','input':it.get('rawInput') or {'description':it.get('title','')}}]})
            if it.get('status') in ('completed','failed'):
                pieces=[]
                if it.get('rawOutput') is not None:pieces.append(json.dumps(it['rawOutput'],ensure_ascii=False) if not isinstance(it['rawOutput'],str) else it['rawOutput'])
                for block in it.get('content') or []:
                    if block.get('type')=='diff':
                        pieces.append(''.join(difflib.unified_diff((block.get('oldText') or '').splitlines(True),(block.get('newText') or '').splitlines(True),fromfile=block.get('path','before'),tofile=block.get('path','after'))))
                    else:pieces.append((block.get('content') or {}).get('text') or json.dumps(block,ensure_ascii=False))
                text='\n'.join(pieces)
                if self.tool_results.get(key)!=text:
                    self.tool_results[key]=text
                    await self.emit('user',message={'role':'user','content':[{'type':'tool_result','tool_use_id':key,'content':text,'is_error':it['status']=='failed'}]})
        elif e['type']=='state':
            self.permissions=e.get('permissions',[]);self.version+=1
            if e.get('error'):self.error=e['error']
            await self.refresh()
        elif e['type']=='meta' and e['meta'].get('title'):
            await self.emit('custom-title',customTitle=e['meta']['title'])

    async def consume(self):
        try:
            while True:
                e=await self.events.get()
                try:
                    if e.get('type')=='resync':
                        raise RuntimeError('原生事件积压，已停止本轮以避免漏掉工具记录。')
                    await self.event(e)
                finally:self.events.task_done()
        except asyncio.CancelledError:raise
        except Exception as exc:
            self.error='原生事件记录失败：'+str(exc)
            self.task.cancel()  # run的finally负责停止本会话，不能让没有记录的操作继续。


    async def configure(self):
        await self.native.connect()
        await self.native.choose_model(self.model)
        value={'default':'default','plan':'plan'}.get(self.mode)
        if value is None:raise HTTPException(400,'Antigravity当前只接入逐项确认和计划模式')
        await self.native.client.call('session/set_config_option',{'sessionId':self.native.meta['native_id'],'configId':'mode','value':value})

    async def run(self):
        try:
            self.native=await ag.get_session(self.session_id)
            self.events=asyncio.Queue(maxsize=1024);self.native.sinks.add(self.events)
            self.pump=asyncio.create_task(self.consume())
            while True:
                try:text=await asyncio.wait_for(self.inbox.get(),600)
                except asyncio.TimeoutError:break
                self.turn=True;self.error='';self._said=text;self.set_phase('starting')
                await self.emit('user',message={'role':'user','content':text})
                try:
                    row=await asyncio.to_thread(active_account,self.account)
                    if row['id']!=self.native.meta['account']:raise HTTPException(409,ag.CROSS_ACCOUNT_NOTE)
                    await self.configure();self.set_phase('waiting')
                    await ag.prompt(self.session_id,ag.PromptBody(account=row['id'],text=text,model=self.model))
                    await self.native.task
                    # record已入队后再等一次队列排空，保证末段内容先于结束状态下发。
                    await self.events.join()
                    if self.native.error:self.error=self.native.error
                except Exception as exc:
                    self.error=str(getattr(exc,'detail',exc));await self.emit('system',subtype='acp_error',content=self.error)
                finally:
                    self.turn=False;self.results+=1;self.permissions=[];self.set_phase('')
                    await self.refresh()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            self.error=str(getattr(exc,'detail',exc))
        finally:
            if self.native:
                self.native.sinks.discard(self.events)
                if self.native.busy:
                    with contextlib.suppress(Exception):await ag.stop(self.session_id)
                if self.native.client:
                    with contextlib.suppress(Exception):await self.native.client.close()
            if self.pump:self.pump.cancel()
            self.turn=False;self.permissions=[];self.version+=1
            with contextlib.suppress(Exception):await self.refresh()
            if DRIVERS.get(self.session_id) is self:DRIVERS.pop(self.session_id,None)

    async def interrupt(self):
        while not self.inbox.empty():self.inbox.get_nowait()
        if self.native and self.native.busy:await ag.stop(self.session_id)
        elif self.turn:self.task.cancel()
    async def kill(self):
        self.forced=True;await self.interrupt();self.task.cancel()
    async def set_mode(self, mode):
        if mode not in MODES:raise HTTPException(400,'该权限模式尚未适配Antigravity')
        if self.running:raise HTTPException(409,'请先停止或等待这一轮结束再切换权限模式')
        self.mode=mode;self.version+=1
    async def set_model(self, model):
        if self.running:raise HTTPException(409,'请先停止或等待这一轮结束再切换模型')
        if not model_known(self.account,model):raise HTTPException(400,f'号 {self.account} 没有模型 {model}，能选的是：{model_choices(self.account)}')
        if self.native and self.native.client:
            await self.native.connect()
            await self.native.choose_model(model)  # 先让原生引擎确认，再记本地选择；不能只改显示值。
        self.model=model;self.version+=1


class Birth(routes.Birth):
    own_title=True   # 第一句话前 60 字写成 last-prompt 作兜底显示，不当成用户起的名字；分身、子会话的名字由 naming.assign 写（ChildBirth）
    async def before(self,row):
        """起 agy 之前先做的，返回 agy 会话编号：新建是 None（第一轮 init 再记），分身是 /fork 分出来的（ChildBirth）。"""
        return None
    async def card_step(self):
        await asyncio.to_thread(personas.remember,self.sid,self.card,personas.folder(self.sid))   # 不用人设卡什么都不记
    async def first_records(self,path,meta):
        """说明目录和记录开头：人设卡、工作设备写成 GEMINI.md（要在 sessions/<ID>/ 建好以后），记录第一条是 acp_init，返回它的 uuid。"""
        await asyncio.to_thread(write_rules,self.sid,self.me.name)
        return await asyncio.to_thread(append,path,meta,'system',subtype='acp_init',content='Antigravity原生会话',parentUuid=None)
    async def run(self):
        try:
            body=self.body;row=await asyncio.to_thread(active_account,self.account)
            if self.stopped:return
            # 热会话名额（accounts/hot_slots.py）：新会话、分身、子会话的第一句也要占一个名额，起 agy（分身的 /fork）之前先过，满了照新建失败报出原因
            from accounts import hot_slots
            if why:=await asyncio.to_thread(hot_slots.gate,self.sid,self.account,users.owner_of(self.sid) or self.me.name,None):return self.fail(why)
            native_id=await self.before(row)
            if self.stopped:return
            await asyncio.to_thread(users.claim,self.sid,self.me,body.visible)
            # 下面三样同 routes.Birth，都在起 agy 之前记下：工作设备（门卫按它放行，说明里按它写能用的设备）、人设卡快照（资料写到 personas.folder）、
            # 从哪几条待办开出（没建成在 finally 里撤掉）
            if self.work:
                from remote import workdev
                await asyncio.to_thread(workdev.start,self.sid,self.me.name,*self.work)
            await self.card_step()
            if body.todos:
                self.todo_groups=await asyncio.to_thread(todos.born,self.me.name,body.todos,self.sid);self.todos_born=True
            meta={'id':self.sid,'account':row['id'],'cwd':str(self.cwd),'title':body.text[:60] or 'Antigravity',
                  'native_id':native_id,'updated':time.time(),'model':self.model,'viewer_account':self.account,'viewer_owner':self.me.name}
            native=ag.Session(meta);await native.save();ag.SESSIONS[self.sid]=native;KNOWN.add(self.sid)
            path=mirror_path(self.sid,str(self.cwd))
            init=await self.first_records(path,meta)   # 说明目录和记录开头（分身抄父会话的，见 ChildBirth）
            if init and (hooks:=(self.card or {}).get('hooks')):   # agy 的非交互模式没有钩子入口：卡照用（正文、资料），钩子不生效，建的时候照实提示一次
                n=sum(len(g.get('hooks') or []) for groups in hooks.values() for g in groups)
                await asyncio.to_thread(append,path,meta,'system',subtype='acp_notice',parentUuid=init,
                                        content=f'反重力会话没有钩子：人设卡「{self.card["name"]}」上的 {n} 个钩子在这个会话里不生效，卡的正文和补充资料照常用。')
            if self.own_title:await asyncio.to_thread(append,path,meta,'last-prompt',lastPrompt=meta['title'])
            # 原索引本来按project_roots扫描；先登记新文件，侧栏无需等下一次全量清点。
            where=getattr(sys_module('core.side'),'where',None)
            if where is not None:await asyncio.to_thread(where.launched,self.sid,root_path(),str(self.cwd))
            if self.stopped:return
            tab=await push.open_tab_async(hostfs.Path(str(path)),True)
            tabmod.remember_account(tab,self.account)
            await tabmod.remember_mode(tab,self.mode)
            await tabmod.saved(tabmod.remember_model(tab,{'model':self.model,'t':time.time()}),'模型')
            if body.effort:   # 还没用上：agy 带着 --effort 起来时 effort_live 标上
                await tabmod.saved(tabmod.remember_effort(tab,{'effort':body.effort,'t':time.time(),'on':None}),'思考强度')
            tabmod.remember_tags(tab.id,body.tags+self.todo_groups)   # 从待办页开出的，连同那几条的分组名（todos.born）
            if self.stopped:return
            text,shots=await asyncio.to_thread(with_uploads,tab,body.text,body.images)   # 新会话第一句只能贴图，回形针要等会话建好
            self.driver=tab.driver=Driver(self.sid,str(self.cwd),False,self.account,self.mode,self.model,effort=body.effort)
            self.driver.send(text,shots)
            self.born=tab.brief()
        except Exception as exc:self.error=str(getattr(exc,'detail',exc))
        finally:
            self.done_at=time.monotonic()
            if self.error and self.todos_born:   # 会话没建成，待办上记的开出、认领都不成立（同 routes.Birth）
                try:await asyncio.to_thread(todos.unborn,self.me.name,self.sid)
                except todos.Bad as e:print(f'新建反重力会话 {self.sid} 没建成，待办上的开出记录撤不掉：{e}',flush=True)


# —— 分身、子会话（分身用 agy 原生的 /fork 并自动写入信任工作目录；支持子会话开在反重力号上或从反重力会话开到 Claude 号上）——
# ccsub new 进 family.routes.spawn_child（wrap_spawn 挂接）：反重力会话分身、--fresh --account <反重力号> 开子会话交给 native_spawn；
# 反重力会话 --fresh 开到 Claude、GPT 号上的照原来的走，模型不跟父会话（family.routes.parent_model）。停下汇报：驱动一轮结束交给 after_round。

# 插话分身交给分身的任务说明：同 subsessions.HANDOFF_BRIEF，去掉只有 Claude Code 才有的「被打断的工具显示成被用户拒绝」那几句（agy 停下时在跑的那一步照实是没做完）
NATIVE_HANDOFF_BRIEF=("用户在你干活时插了一句话，你手上那件事交给你接着做完：打断前做到哪、接下来打算怎么做，你都知道。"
                      "被打断时正在跑的那一步可能没做完：先看一眼现状，该重跑就重跑，再接着做。用户插的那句话由那边回答，你看不到，也不用管。")


def copy_records(src,dst,sid,upto=None):
    """分身的镜像记录：父会话的记录（镜像，或切进来以后的那份 Claude 会话文件）整份抄过来、sessionId 换成分身的，网页上分叉前的对话照样看得到；
    名字（custom-title）不抄，分身的名字由 naming.assign 另写。agy 那边的上下文在 /fork 分出来的会话里，和这份记录无关。"""
    out=[]
    for raw in hostfs.Path(str(src)).read_text(errors='replace').splitlines():
        try:e=json.loads(raw)
        except ValueError:continue
        if not isinstance(e,dict) or e.get('type')=='custom-title':continue
        if 'sessionId' in e:e['sessionId']=sid
        out.append(json.dumps(e,ensure_ascii=False)+'\n')
        if upto and e.get('uuid')==upto:break   # 插话分身只抄到分叉点（之后父会话收到的插话不进分身）
    ag.mkdir(dst.parent)
    with ag.native_open(dst,'x') as f:f.write(''.join(out))


def copy_rules(src,dst):
    """分身的说明目录：父会话的 GEMINI.md（人设卡、工作设备，父会话新建时的快照）照抄，分身起 agy 时读到的说明和父会话一字不差。父会话没有就不建。"""
    f=rules_dir(src)/'GEMINI.md'
    if not f.is_file():return
    d=ag.mkdir(rules_dir(dst));tmp=d/'.GEMINI.md.tmp'
    with ag.native_open(tmp,'w') as out:out.write(f.read_text())
    ag.native_replace(tmp,d/'GEMINI.md')


class ChildBirth(Birth):
    """ccsub new 开在反重力号上的分身、子会话（native_spawn 建）：照新建（Birth.run）走，不同的几处：人设卡照搬父会话的快照（personas.inherit，
    同 routes.Birth 的 inherit_from）；分身先用 agy 的 /fork 分出 agy 会话（antigravity.fork_native，几秒），说明目录的 GEMINI.md 和记录抄父会话的；
    名字不拿第一句话（naming.assign 已经定了）；没建成当成它出错停下，报回父会话（同 routes.Birth）。"""
    own_title=False
    note=None   # 子会话跟着的模型这个号不认、照表换了一个（usable_model）：记录里写一条，不悄悄换
    forked=fork_at=None   # 插话分身：native_spawn 当场分好的 agy 会话编号，记录抄到哪一条（handoff 给的 at）
    async def before(self,row):
        if not self.fork_from:return None
        if self.forked:return self.forked
        pm=await asyncio.to_thread(native_meta,self.fork_from)
        try:return await asyncio.to_thread(ag.fork_native,row['id'],pm['native_id'],str(self.cwd),self.model)
        except RuntimeError as e:raise RuntimeError(f'agy 分叉会话没成功：{e}') from None
    async def card_step(self):
        await asyncio.to_thread(personas.inherit,self.sid,self.inherit_from)
        self.card=personas.of_session(self.sid)   # 子会话的「钩子不生效」提示照新建那样写（Birth.run）
    async def first_records(self,path,meta):
        if self.fork_from:   # 父会话的开头（连同钩子不生效那条）照抄，不另写
            await asyncio.to_thread(copy_rules,self.fork_from,self.sid)
            await asyncio.to_thread(copy_records,self.ctx_path,path,self.sid,self.fork_at)
            init=None
        else:
            init=await super().first_records(path,meta)
        if self.note:
            await asyncio.to_thread(append,path,meta,'system',subtype='acp_notice',parentUuid=agy_print.last_link(path),content=self.note)
        return init
    async def run(self):
        await super().run()
        from family import subsessions
        if self.error:
            subsessions.turn_ended(self.sid,{'text':f'{subsessions.KINDS[bool(self.fork_from)]}没建成：{self.error}','error':True})
        else:   # 第一句已经交给驱动、由它写进记录（不经提交前的钩子，不会被扔掉）：开工了，之后用户自己在里面说话不叫醒父会话（同 say_watch 认到第一句）
            subsessions.opened(self.sid)


async def fork_check(tab):
    """反重力会话分身前当场做得完的几样，返回父会话的 meta：插话分身经 wrap_child_check 在打断这一轮之前调（不然停下了才发现分不出去，手上的活白停）；
    ccsub new 分身在 native_spawn 里照样查一遍。"""
    from family import groupchat, subsessions
    Bad=subsessions.Bad
    if tab.sid in SWITCHING:raise Bad('这个会话正在切换账号，请等切换完成后再分身')
    if not USE_PRINT:raise Bad('Antigravity 会话的分身、子会话只接在非交互驱动上，现在用的是 ACP 驱动')
    if groupchat.root_of(tab.sid):raise Bad('群聊里的会话还不能分身或开子会话到 Antigravity 号上；可以加 --fresh 开到 Claude、GPT 号上')
    try:row=await asyncio.to_thread(active_account,tab.account)
    except HTTPException as e:raise Bad(f'{tab.account}：{e.detail}') from None
    pm=await asyncio.to_thread(native_meta,tab.sid)
    if not pm or not pm.get('native_id'):raise Bad('这个会话在 Antigravity 那边还没有会话（还没回过一句话），没有可以分叉的；可以加 --fresh 开子会话')
    if pm.get('account')!=row['id']:raise Bad(ag.CROSS_ACCOUNT_NOTE)
    if tab.mode not in MODES:raise Bad(f'Antigravity 会话没有「{tab.mode}」这个权限模式（这个会话用的就是它），不能分身')
    return pm


async def native_spawn(tab,owner,brief,fork,name,at=None,model=None,effort=None,pick=None):
    """反重力会话分身、开子会话到反重力号上（wrap_spawn 交过来，写法照 family.routes.spawn_child）：只做当场做得完的检查，交给 ChildBirth 在后台建
    （分身的 /fork 要几秒，也在后台）。分身沿用父会话的号、模型；子会话用 --account 点名的反重力号，模型用点名的，没点名的跟父会话（父会话是反重力会话），
    再不然用这个人在那个号上最近一次会话的模型（recent_model），这个号不认就照表换一个、记录里写明。思考强度不跟父会话（同 Claude 分身），没给就按 agy 自己的默认。
    反重力号不计额度，不核对额度。"""
    from family import groupchat, subsessions, routes as fr
    from convo import naming
    from remote import devices, sshgw, workdev
    Bad=subsessions.Bad
    parent=tab.sid
    if not USE_PRINT:raise Bad('Antigravity 会话的分身、子会话只接在非交互驱动上，现在用的是 ACP 驱动')
    if isolation.for_sid(parent):raise Bad('独立环境的会话不能分身、开子会话')
    if groupchat.root_of(parent):raise Bad('群聊里的会话还不能分身或开子会话到 Antigravity 号上；可以加 --fresh 开到 Claude、GPT 号上')
    if effort and effort not in agy_print.EFFORTS:raise Bad(f'--effort {effort}：思考强度只能是 {"、".join(agy_print.EFFORTS)}')
    account=tab.account if fork else pick
    try:
        check_paid(users.Who(owner,owner in users.ADMINS),parent,account)
        row=await asyncio.to_thread(active_account,account)
    except HTTPException as e:raise Bad(f'{account}：{e.detail}') from None
    if model and not await asyncio.to_thread(model_known,account,model):raise Bad(f'--model {model}：号 {account} 能用的模型是 {await asyncio.to_thread(model_choices,account)}')
    pm=await asyncio.to_thread(native_meta,parent) if is_tab(tab) else None
    note=None
    if fork:
        if not pm or not pm.get('native_id'):raise Bad('这个会话在 Antigravity 那边还没有会话（还没回过一句话），没有可以分叉的；可以加 --fresh 开子会话')
        if pm.get('account')!=row['id']:raise Bad(ag.CROSS_ACCOUNT_NOTE)
        use=pm.get('model') or tab.model or default_model(row['id'])
    else:
        use=model or (pm or {}).get('model') or await asyncio.to_thread(recent_model,row['id'],owner)
        if not model:   # 点名的照用（不对由 agy 报原话），跟来的这个号不认就换（同 switch_in）
            use,gone=await asyncio.to_thread(usable_model,row['id'],use)
            if gone:note=f'{account} 现在没有 {gone} 这个模型（agy models 里没有），这个子会话改用 {use}；要换别的模型照常在模型菜单里选。'
    if tab.mode not in MODES:raise Bad(f'Antigravity 会话没有「{tab.mode}」这个权限模式（这个会话用的就是它），开不到 Antigravity 号上；可以开到 Claude、GPT 号上')
    cwd=await asyncio.to_thread(tab.cwd)
    if not cwd:raise Bad('这个会话的记录里找不到工作目录，不能分身、开子会话')
    forked=None
    if fork and at:   # 插话分身（family.routes.handoff）：父会话这一轮已经停下，返回以后马上要把用户插的话发给它。agy 的 /fork 不能指定分叉点
        # （Claude 有 resume_session_at），所以当场分好再返回（几秒），插的话就进不了分身；分身的记录只抄到 at 那一条
        brief=NATIVE_HANDOFF_BRIEF
        try:forked=await asyncio.to_thread(ag.fork_native,row['id'],pm['native_id'],str(cwd),use)
        except RuntimeError as e:raise Bad(f'agy 分叉会话没成功：{e}') from None
    me=users.Who(owner,owner in users.ADMINS)
    body=routes.NewSession(cwd=cwd,text=fr.brief_text(parent,brief,fork),account=account,mode=tab.mode,model=use,effort=effort,
                           visible=users.share(parent)['visible'] or None,persona='',tags=list(tabmod.tags.get(tab.id,[])))
    work=None
    if devices.ENABLED:   # 工作设备：父会话取消了哪些，子会话也取消哪些（同 spawn_child）
        mine=await asyncio.to_thread(sshgw.targets,owner)
        try:work=(workdev.check([n for n in workdev.off(parent) if n in mine],mine),mine)
        except workdev.Bad as e:raise Bad(str(e)) from None
    b=ChildBirth(me,body,hostfs.Path(cwd),account,use,tab.mode,None,work)
    b.inherit_from,b.note=parent,note
    if fork:b.fork_from,b.ctx_path,b.forked,b.fork_at=parent,tab.session.path,forked,at
    await asyncio.to_thread(subsessions.add,b.sid,parent,owner,fork,brief)   # 建之前记下：它很快停下、没建成也认得出来
    try:naming.assign(b.sid,name)
    except HTTPException as e:
        subsessions.forget(b.sid)
        raise Bad(f'--name {e.detail}') from None
    routes.births[b.id]=b;asyncio.create_task(b.run());b.pushed=b.key()
    return b.sid


def after_round(d):
    """反重力会话一轮结束（PrintDriver.run，插话停下的那一轮不算）：照 Claude 会话的 accounts.routes.after_turn 记下干完的时刻（侧边栏未读），
    核对传给它的话进没进记录，再交给 subsessions.turn_ended：是分身、子会话就记下最后说的话等着报回父会话，有人传过话的就是回话。
    after_turn 别的几样（按 Claude 会话文件补记调用、查 Claude 号的限额）对反重力号不适用，不调它。"""
    from core import side
    from family import subsessions
    sid=d.session_id
    side.turn_done[sid]=time.time();side.save_seen()
    tab=next((t for t in list(tabmod.tabs.values()) if t.sid==sid),None)
    from core import notify   # 完工提醒：同 Claude 会话（accounts.routes.after_turn）
    notify.turn_ended(tab,'error' if getattr(d,'error',None) else 'done',getattr(d,'last_reply',None))
    if tab and (waiting:=subsessions.unlanded(sid)):
        try:
            tab.session.poll()
            for rid,text,at in waiting:
                if tabmod.said_in(tab,text,at):subsessions.relay_landed(rid)
        except OSError as e:print(f'反重力会话 {sid} 停下时核对传话进没进记录出错，交给 say_watch 接着看：{e}',flush=True)
    subsessions.turn_ended(sid,d.last_reply)


def sys_module(name):
    import sys
    return sys.modules.get(name)


async def create(body,me):
    if not me.name:raise HTTPException(401,'请先登录查看器')
    check_paid(me,None,body.account)
    reject_unsupported(body)
    if not body.text.strip() and not body.images:raise HTTPException(400,'请输入内容')
    check_images(body.images)   # 图不对当场报错，不先建出一个没有第一句的会话
    if body.environment!='shared':raise HTTPException(400,'Antigravity独立系统环境暂未接入')
    card=work=None
    if not USE_PRINT:   # 人设卡、待办、工作设备、思考强度只有非交互驱动接了；切回 ACP 驱动照旧拒发
        if body.persona or body.todos or body.devicesOff:raise HTTPException(400,'Antigravity的人设卡、待办和设备限制暂未适配（ACP 驱动）；请在新会话页清除这些选项。')
        if body.effort:raise HTTPException(400,'Antigravity思考强度切换暂未接入（ACP 驱动），请使用模型默认值。')
    else:   # 核对照 routes.new_session：都在真建会话之前，哪样不对当场报错
        if body.effort is not None and body.effort not in agy_print.EFFORTS:raise HTTPException(400,f'不支持该思考强度：{body.effort}')
        if body.todos:body.todos=await asyncio.to_thread(routes.todo_call,todos.check,me.name,body.todos)
        card=routes.persona_call(personas.pick,me.name,body.persona,body.personaConsent)
        from remote import devices,sshgw,workdev
        if devices.ENABLED:   # 开了门卫才有设备
            mine=sshgw.targets(me.name)
            try:work=(workdev.check(body.devicesOff,mine),mine)
            except workdev.Bad as e:raise HTTPException(400,str(e))
    if body.mode not in (None,*MODES):raise HTTPException(400,'Antigravity还没有适配这个权限模式，请换一个。')
    row=await asyncio.to_thread(active_account,body.account)
    cwd=hostfs.Path(body.cwd.strip() or '~').expanduser()
    if not await asyncio.to_thread(cwd.is_dir):raise HTTPException(400,'工作目录不存在')
    model=body.model or default_model(row['id'])
    if not model_known(body.account,model):raise HTTPException(400,f'号 {body.account} 没有模型 {model}，能选的是：{model_choices(body.account)}')
    b=Birth(me,body,cwd,body.account,model,body.mode or MODES[0],card,work)
    routes.births[b.id]=b;asyncio.create_task(b.run());b.pushed=b.key()
    return b.message()


async def say(tid,body,me,lead='',qun=True):
    tab=used_tab(tid,me);reject_unsupported(body,allow_compact=True)
    check_paid(me,tab.sid,tab.account)
    if USE_PRINT and body.text.strip()=='/compact':
        switch_guard(tab)
        if lead:raise HTTPException(400,'压缩上下文不能作为插话分身发送，请直接发送 /compact。')
        if body.images or body.files or (body.staged and routes.staged.get(tid)):
            raise HTTPException(400,'执行 /compact 时不能同时附带图片、附件或待发消息，请单独发送 /compact。')
        await asyncio.to_thread(active_account,tab.account)
        async with tab.say_lock:
            switch_guard(tab)
            d=tab.driver
            if d and d.running:raise HTTPException(409,'正在回复，请先停止或等待这一轮结束再压缩上下文')
            meta=await asyncio.to_thread(native_meta,tab.sid)
            if meta and (meta.get('carry_import') or meta.get('carry')):
                raise HTTPException(409,'还有未完成的历史导入，请等导入完成后再压缩上下文')
            if not meta or not meta.get('native_id'):
                raise HTTPException(409,'这个会话还没有可压缩的对话记录')
            d=tab.connect();d.send('/compact');tab.unsent=body.nonce
        return tab.brief()
    if lead and not USE_PRINT:raise HTTPException(400,'原生会话的插话分身只接在非交互驱动上，现在用的是 ACP 驱动')
    if body.staged and not USE_PRINT:raise HTTPException(400,'原生会话的待发合并暂未接入（ACP 驱动）')
    queued=[x['text'] for x in routes.staged.get(tid,[])] if body.staged else []
    if not body.text.strip() and not body.images and not body.files and not queued:raise HTTPException(400,'请输入内容')
    await asyncio.to_thread(active_account,tab.account)
    async with tab.say_lock:
        d=tab.driver
        if d and d.running and not USE_PRINT:raise HTTPException(409,'请先停止或等待当前回复结束')
        text,shots=await asyncio.to_thread(with_uploads,tab,body.text,body.images,body.files)
        d=tab.connect()
        # 非交互驱动：正在干活时用户发话排在这一轮后面，等这一轮做完再发（避免长生成中途被打断作废；要立即打断用停止按钮）。
        # 插话分身（lead）照旧先停：手上的活已经交给分身了。待发的话在前、这一句在后，各是一段文字（同 chat.Driver.send）
        notes,note,upto=[],'',0.0
        if USE_PRINT and not d.running:   # 新的一轮（插话停下再发的不算），同 routes.say_in：是子会话的话，用户自己开的这一轮停下不叫醒父会话（subsessions.user_drove）；
            # 是父会话的话，攒着等它下一轮的汇报（用户自己在分身里说话引起的）拼成一段放在这句话前面
            from family import subsessions
            if subsessions.parent_of(tab.sid) and not await asyncio.to_thread(subsessions.is_opening,tab.sid):
                await asyncio.to_thread(subsessions.user_drove,tab.sid)
            if notes:=await asyncio.to_thread(subsessions.quiet_due,tab.sid):
                upto=time.time();note=await asyncio.to_thread(subsessions.compose,notes)
        # lead：插话分身的交接说明（family.routes.handoff），同 routes.say_in 放在汇报后面、待发前面，各是一段文字
        stopped=[STOP_NOTE] if USE_PRINT and getattr(tab,'agy_stopped',False) else []   # 上一轮是用户按停止停下的：告诉 AI（STOP_NOTE）
        if USE_PRINT:d.send(text,shots,[*stopped,*await asyncio.to_thread(device_note,tab.sid),*([note] if note else []),*([lead] if lead else []),*queued],cut=bool(lead))
        else:d.send(text,shots)
        if stopped:tab.agy_stopped=False
        if notes:   # 交出去了才算报过（同 routes.speak_later）
            from core import side
            await asyncio.to_thread(subsessions.reported,notes,tab.sid,upto);side.report_seen(notes,upto)
        tab.unsent=body.nonce
        if queued:routes.staged.pop(tab.id,None);routes.save_staged()   # 交出去了才清空待发（同 routes.speak_later）
    return tab.brief()


async def hot_gate(tid,me):
    """网页上往反重力会话发话（wrap_say 进 say 之前，含 /compact）：过热会话名额（accounts/hot_slots.py），冷了回来要占一个名额，
    满了直接退回、不换号（同 routes.hand_over，前端 send-fix.js 认 HOT_FULL 把话放回输入框）。先照 say 认一遍能不能用这个会话，不对外人说名额。"""
    from accounts import hot_slots
    tab=used_tab(tid,me)
    if why:=await asyncio.to_thread(hot_slots.gate_tab,tab,users.owner_of(tab.sid) or me.name):raise HTTPException(429,why)


async def native_hand_over(tab,me,text,images=None,extra=None,stops=None):
    """查看器替人发的话（ccsub 传话等，routes.speak → hand_over）进反重力会话：不核对 Claude 额度、不换号（反重力号不计额度），
    照网页发话那样交给驱动。正在干活时不打断，排在这一轮后面：传话、汇报是别的会话替它发的，不该替用户停掉正在做的活
    （Claude 会话收到传话也不停这一轮）；用户自己插话才先停再发（say）。"""
    if not USE_PRINT:raise HTTPException(400,'原生会话的传话暂未接入（ACP 驱动）')
    check_paid(me,tab.sid,tab.account)
    from accounts import hot_slots   # 热会话名额：传话、汇报叫醒冷了的会话同样要占名额，满了退回、照各自被拒的规矩报回去（同 routes.hand_over）
    if why:=await asyncio.to_thread(hot_slots.gate_tab,tab,users.owner_of(tab.sid) or me.name):raise HTTPException(429,why)
    async with tab.speak_lock:
        if stops is not None and stops!=tab.stops:raise HTTPException(409,routes.STOPPED_TEXT)
        await asyncio.to_thread(active_account,tab.account)
        text,shots=await asyncio.to_thread(with_uploads,tab,text,images)
        tab.connect().send(text,shots,[*await asyncio.to_thread(device_note,tab.sid),*(extra or [])])
        tab.unsent=None


class Decision(BaseModel):option:str


@router.post('/api/tabs/{tid}/native-permission/{permission}',dependencies=[Depends(full_only)])
async def decide(tid:str,permission:str,body:Decision,me:users.Who=Depends(who)):
    tab=used_tab(tid,me)
    if not is_tab(tab):raise HTTPException(400,'这不是原生ACP会话')
    await ag.approve(tab.sid,permission,ag.ApprovalBody(option=body.option))
    return tab.brief()


# 下列适配函数以原函数的全局空间编译；原引用保留，旧请求不受影响。
def wrap_config(me=None):return _acp_bridge.config_extend(_acp_bridge.BASE['config'](me),me)
def wrap_roots(owner=None,internal=False):
    yield from _acp_bridge.BASE['roots'](owner,internal)
    if _acp_bridge.ag.enabled():yield _acp_bridge.root_path()
async def wrap_new(body,me=None):
    if _acp_bridge.account_row(body.account):return await _acp_bridge.create(body,me)
    return await _acp_bridge.BASE['new'](body,me)
async def wrap_say(tid,body,me,lead='',qun=True):
    tab=_acp_bridge.tabmod.tabs.get(tid)
    if tab and _acp_bridge.is_tab(tab):
        await _acp_bridge.hot_gate(tid,me)   # 热会话名额：交给驱动之前过，满了 429（见 hot_gate）
        return await _acp_bridge.say(tid,body,me,lead,qun)
    return await _acp_bridge.BASE['say'](tid,body,me,lead,qun)
def wrap_connect(self):
    if not _acp_bridge.is_tab(self):return _acp_bridge.BASE['connect'](self)
    _acp_bridge.switch_guard(self)
    self.seen=_acp_bridge.time.monotonic()
    cur=_acp_bridge.tabmod.tabs.setdefault(self.id,self)
    if cur is not self:return cur.connect()
    if self.driver and self.driver.alive:return self.driver
    self.driver=_acp_bridge.DRIVERS.get(self.sid)
    if not self.driver or not self.driver.alive:
        self.driver=_acp_bridge.Driver(self.sid,self.cwd(),True,self.account,self.mode,self.model,effort=self.effort)
    return self.driver

def wrap_brief(self):
    out=_acp_bridge.BASE['brief'](self)
    if _acp_bridge.is_tab(self):
        d=self.driver
        # 插话分身（family.routes.handoff）只接在非交互驱动上；别的条件（独立环境、子会话表坏了）照原 brief 算的
        out.update(engine='acp',handoff=bool(out.get('handoff')) and _acp_bridge.USE_PRINT,forceStop=True,modes=list(_acp_bridge.MODES),nativeFeatures=list(_acp_bridge.native_features()),
                   runMode=self.mode,
                   # 菜单只列基础名：带档位的旧编号报成基础名；nativeEffort 是这一轮真带的那档（没定过的有几档按 high，只有一档的是 null）
                   **dict(zip(('runModel','nativeEffort'),_acp_bridge.launch_pair(self.account,(d.model if d else self.model) or _acp_bridge.default_for(self.account),(_acp_bridge.tabmod.efforts.get(self.id) or {}).get('effort')))),
                   nativePermissions=d.permissions if d else [],
                   # 照 create/say/wrap_* 实际拒发的列（前端眼下不读它，给接口和调试看）
                   nativeUnsupported=[*(('人设卡的钩子',)if _acp_bridge.USE_PRINT else('图片','插话','待发合并','传话','人设卡','待办','设备限制','思考强度','跨引擎切换')),
                                      *(('除 /compact 外的斜杠命令',)if _acp_bridge.USE_PRINT else('分身','定时任务','斜杠命令')),'独立环境'],
                   nativeBilling=self.account in _acp_bridge.ag.instance.NATIVE)
    elif out.get('engine')=='acp':
        # 切到 Claude、GPT 号的会话：复制出来的记录里还有反重力那几轮，解析时把会话信息标成了 acp（wrap_assistant），brief 摊开 info 就带了出去，
        # 前端会照它当成反重力会话、切回去不弹确认。现在不是反重力会话就不带
        out.pop('engine',None)
    return out

def wrap_sync_model(self):
    if _acp_bridge.is_tab(self):return
    return _acp_bridge.BASE['sync_model'](self)
def wrap_sync_effort(self):
    if _acp_bridge.is_tab(self):return
    return _acp_bridge.BASE['sync_effort'](self)
def native_item_state(self):
    cached=getattr(self,'_native_items',None)
    if not cached or cached[0]!=self.gen:
        cached=self._native_items=(self.gen,{},{})
    return cached[1],cached[2]


def parsed_thinking(self,e):
    # 补读记录不经过 on_assistant：不改变上下文、用量、模型，也不加入对话链。
    index,thoughts=native_item_state(self)
    if e.get('notice'):
        self.add({'kind':'notice','text':e['notice']},e)
        return
    mid=e.get('mid')
    text=e.get('thinking',thoughts.get(mid) if e.get('final') else None)
    if not mid or not isinstance(text,str) or not text.strip():return
    thoughts[mid]=text
    # 一步的正文会拆成很多块，只挂在第一块，避免把长思考随每块重复传给网页。
    targets=[i for i in index.get(mid,[]) if self.items[i].get('nativeStep',mid)==mid][:1]
    if not targets and e.get('final'):
        self.add({'kind':'text','text':'','mid':mid,'model':e.get('model'),
                  'nativeStep':mid,'nativeThinking':text},e)
        targets=[len(self.items)-1];index[mid]=targets
    changed=False
    for i in targets:
        if self.items[i].get('nativeThinking')==text:continue
        self.items[i]={**self.items[i],'nativeThinking':text};changed=True
    if changed:
        # 原推送只追加条目；迟到的思考改了旧条目，要按现成换代机制补拉。
        self.gen=uuid.uuid4().hex[:8];self._native_items=(self.gen,index,thoughts)


def wrap_ingest(self,e):
    if e.get('type')=='native-thinking' and e.get('engine')=='acp':
        self.dup=e.get('uuid') in self.seq_of or e.get('copyOf') in self.seq_of
        if not self.dup:_acp_bridge.parsed_thinking(self,e)
        return
    return _acp_bridge.BASE['ingest'](self,e)


def parsed_native(self,e,before):
    from core import api_calls,rates
    msg=e['message'];mid=msg.get('id')
    index,thoughts=native_item_state(self)
    account=api_calls.INDEX.account(mid)
    if account is None:
        api_calls.INDEX.refresh();account=api_calls.INDEX.account(mid)
    model=msg.get('model') or '';pricing=rates.native_model(model,account,e.get('timestamp'))
    status=('priced' if rates.rate(rates.load(True),pricing) else 'history') if msg.get('usage') else 'pending'
    meta={'model':model,'pricingModel':pricing,'nativePricing':status}
    if e.get('effort'):meta['effort']=e['effort']
    for i in range(before,len(self.items)):
        self.items[i]={**self.items[i],**meta,'nativeStep':mid,**({'nativeThinking':thoughts[mid]} if mid in thoughts and not index.get(mid) else {})};index.setdefault(mid,[]).append(i)
    if e.get('nativeUsage'):
        use=self.usage.get(mid)
        update={**meta,'mid':mid,'use':use,'out':use['out'],'ctx':sum(use[k] for k in ('in','cw','cr')),'ts':e.get('timestamp')}
        targets=sorted({i for key in e.get('nativeSteps',[mid]) for i in index.get(key,[])})
        if not targets:
            label='（子代理的一次模型调用）' if e.get('nativeSub') else '（压缩上下文的模型调用）' if e.get('nativeCompact') else '（本次模型调用没有正文）'
            self.add({'kind':'text','text':label,**update,'nativeStep':mid,**({'nativeThinking':thoughts[mid]} if mid in thoughts else {})},e);targets=[len(self.items)-1]
        else:
            for i in targets:self.items[i]={**self.items[i],**update}
        index[mid]=targets
        if e.get('nativeUsageLast'):
            # 原推送只追加新条目；最终回填改变了旧条目，用现成换代补拉一次，避免网页一直停在待核对。
            self.gen=uuid.uuid4().hex[:8];self._native_items=(self.gen,index,thoughts)


def wrap_assistant(self,e):
    before=len(self.items);result=_acp_bridge.BASE['assistant'](self,e)
    if e.get('engine')=='acp':
        _acp_bridge.parsed_native(self,e,before)
        self.info['engine']='acp'
        if e.get('nativeChunk'):
            for item in self.items[before:]:
                item['nativeChunk']=True
                if any(b.get('type')=='thinking' for b in e['message'].get('content',[])):
                    item['kind']='thinking';item.pop('thought',None)
    return result
async def wrap_account(tid,body,me=None):
    tab=_acp_bridge.used_tab(tid,me)
    native,to_native=_acp_bridge.is_tab(tab),bool(_acp_bridge.account_row(body.account))
    if to_native:_acp_bridge.check_paid(me,tab.sid,body.account)
    if body.nativeState is not None and (not native or body.nativeState!=_acp_bridge.native_switch_state(tab)):
        raise _acp_bridge.HTTPException(409,'会话选择已变化，请重新选择目标账号')
    _acp_bridge.switch_guard(tab)
    if native and to_native:return await _acp_bridge.switch_native(tab,body,me)
    if native:return await _acp_bridge.switch_out(tab,body,me)
    if to_native:return await _acp_bridge.switch_in(tab,body,me)
    return await _acp_bridge.BASE['account'](tid,body,me)
async def wrap_model(tid,body,me=None):
    tab=_acp_bridge.used_tab(tid,me)
    if not _acp_bridge.is_tab(tab):return await _acp_bridge.BASE['model'](tid,body,me)
    model=body.model or _acp_bridge.default_for(tab.account)
    d=tab.connect();await d.set_model(model)
    await _acp_bridge.tabmod.saved(_acp_bridge.tabmod.remember_model(tab,{'model':model,'t':_acp_bridge.time.time()}),'模型')
    return tab.brief()
async def wrap_mode(tid,body,me=None):
    tab=_acp_bridge.used_tab(tid,me)
    _acp_bridge.switch_guard(tab)
    if not _acp_bridge.is_tab(tab):return await _acp_bridge.BASE['mode'](tid,body,me)
    if body.mode not in _acp_bridge.MODES:raise _acp_bridge.HTTPException(400,'该权限模式暂未适配Antigravity')
    if tab.driver:await tab.driver.set_mode(body.mode)
    await _acp_bridge.tabmod.remember_mode(tab,body.mode)
    return tab.brief()
async def wrap_effort(tid,body,me=None):
    tab=_acp_bridge.used_tab(tid,me)
    if _acp_bridge.is_tab(tab):return await _acp_bridge.native_effort(tab,body.effort)
    return await _acp_bridge.BASE['effort'](tid,body,me)
async def wrap_info(tid,connect=True,me=None):
    tab=_acp_bridge.seen_tab(tid,me)
    if _acp_bridge.is_tab(tab):return {'model':tab.model,'account':tab.account,'engine':'acp','mode':tab.mode,'usage':{},'mcp':[]}
    return await _acp_bridge.BASE['info'](tid,connect,me)
async def wrap_interrupt(tid,force=False,me=None):
    tab=_acp_bridge.tabmod.tabs.get(tid)
    if not tab or not _acp_bridge.is_tab(tab):return await _acp_bridge.BASE['interrupt'](tid,force,me)
    _acp_bridge.used_tab(tid,me);tab.stops+=1;d=tab.driver
    if not d:return {'ok':True,'noop':True,'running':False}
    queued=d.inbox.qsize();stopped=bool(getattr(d,'turn',False))   # 真停下了一轮：下一句前面告诉 AI 是用户停的（say 的 STOP_NOTE）
    if force:await d.kill()
    else:await d.interrupt()
    if stopped:tab.agy_stopped=True
    if queued and tab.unsent:   # 排在这一轮后面、还没开始的那句跟着停掉了：退回输入框（同原 interrupt），不让它悄悄没了
        tab.rejected={'nonce':tab.unsent,'why':STOPPED_TEXT,'n':next(rejected_n)};tab.unsent=None
    return {'ok':True,'running':d.running,'results':d.results}

def wrap_model_cmd(req,user,sid):
    tab=next((t for t in list(tabs.values()) if t.sid==sid),None)
    if tab and _acp_bridge.is_tab(tab):return _acp_bridge.native_model_cmd(tab,req)
    return _acp_bridge.BASE['model_cmd'](req,user,sid)

async def wrap_spawn(parent,owner,brief,fork,name,at=None,model=None,effort=None,pick=None):
    tab=next((t for t in list(tabs.values()) if t.sid==parent),None)
    if tab and ((fork and _acp_bridge.is_tab(tab)) or (not fork and pick and _acp_bridge.account_row(pick))):
        return await _acp_bridge.native_spawn(tab,owner,brief,fork,name,at,model,effort,pick)
    return await _acp_bridge.BASE['spawn'](parent,owner,brief,fork,name,at,model,effort,pick)

async def wrap_child_check(tab,owner,fork):
    # 插话分身（family.routes.handoff）在打断这一轮之前调它：反重力会话分身要的几样也在这时查完（fork_check）
    cwd=await _acp_bridge.BASE['child_check'](tab,owner,fork)
    if fork and _acp_bridge.is_tab(tab):await _acp_bridge.fork_check(tab)
    return cwd

def wrap_sub_state(sid):
    # 反重力会话的驱动不在 chat.LIVE 里，照原样查会一直当成 gone
    if _acp_bridge.native_sid(sid):
        b=births.get(f'birth-{sid}')
        if b and b.error:return 'failed'
        if b and not b.born:return 'starting'
        d=_acp_bridge.DRIVERS.get(sid)
        if not d or not d.alive:return 'gone'
        return 'running' if d.running else 'idle'
    return _acp_bridge.BASE['sub_state'](sid)

async def wrap_hand_over(tab,me,text,images=None,extra=None,marks=None,switch=True,stops=None,nonce=None):
    if _acp_bridge.is_tab(tab):return await _acp_bridge.native_hand_over(tab,me,text,images,extra,stops)
    return await _acp_bridge.BASE['hand_over'](tab,me,text,images,extra,marks,switch,stops,nonce)


def wrap_family(account):
    if _acp_bridge.ag.enabled() and account in _acp_bridge.ACCOUNT_NAMES:return 'antigravity'
    return _acp_bridge.BASE['family'](account)

def wrap_supported(account,model):
    # core.files.resolve_model 按「模型属于哪一家」核对，反重力号算 antigravity 一家、它的模型却有 gemini、claude、gpt-oss 几家，
    # 照原判断会误判为不支持。反重力号只认这个号从 agy models 取到的表（model_known）。
    if _acp_bridge.ag.enabled() and account in _acp_bridge.ACCOUNT_NAMES:
        return model if _acp_bridge.model_known(account,model) else None
    return _acp_bridge.BASE['supported'](account,model)

def wrap_default(account,env=None):
    # 同上：新建时 Birth 先记账号、那时还没记模型，会落到默认模型；反重力号的默认是 default_model（Gemini 4 Hydrogen），不是 Claude 设置里那个。
    if _acp_bridge.ag.enabled() and account in _acp_bridge.ACCOUNT_NAMES:return _acp_bridge.default_for(account)
    return _acp_bridge.BASE['default'](account,env)

def wrap_next_pick(tab,paid):
    if _acp_bridge.is_tab(tab):return None
    return _acp_bridge.BASE['next_pick'](tab,paid)

async def wrap_commands(tab=None,me=None):
    if tab and _acp_bridge.is_tab(_acp_bridge.seen_tab(tab,me)):
        if _acp_bridge.USE_PRINT:
            return {'commands':[{'name':'compact','desc':'压缩当前对话上下文','hint':''}],'why':''}
        return {'commands':[],'why':'原生会话暂不支持斜杠命令，请使用模型、权限和停止控件。'}
    return await _acp_bridge.BASE['commands'](tab,me)


def bindings():
    from core import routes as core_routes, instance, files as core_files
    from accounts import routes as account_routes
    from core.session import Session
    from family import routes as family_routes
    return [('config',core_routes,'get_config',wrap_config),('roots',isolation,'roots',wrap_roots),
            ('spawn',family_routes,'spawn_child',wrap_spawn),('sub_state',family_routes,'sub_state',wrap_sub_state),
            ('child_check',family_routes,'child_check',wrap_child_check),
            ('new',routes,'new_session',wrap_new),('say',routes,'say_in',wrap_say),
            ('connect',tabmod.Tab,'connect',wrap_connect),('brief',tabmod.Tab,'brief',wrap_brief),
            ('sync_model',tabmod.Tab,'sync_model',wrap_sync_model),('sync_effort',tabmod.Tab,'sync_effort',wrap_sync_effort),
            ('assistant',Session,'on_assistant',wrap_assistant),('ingest',Session,'ingest',wrap_ingest),
            ('account',routes,'set_account',wrap_account),
            ('model',routes,'set_model',wrap_model),('mode',routes,'set_mode',wrap_mode),
            ('effort',routes,'set_effort',wrap_effort),('info',routes,'session_info',wrap_info),
            ('interrupt',routes,'interrupt',wrap_interrupt),('hand_over',routes,'hand_over',wrap_hand_over),
            ('model_cmd',routes,'model_cmd',wrap_model_cmd),
            ('family',instance,'account_family',wrap_family),
            ('next_pick',account_routes,'next_pick',wrap_next_pick),('commands',routes,'slash_commands',wrap_commands),
            ('supported',core_files,'supported_model',wrap_supported),('default',core_files,'default_model',wrap_default)]


def make_steps(expected=None):
    import sys
    from ops.live_updates import Step,replace_function,function_version
    module=sys.modules[__name__]
    steps=[];globals_seen=set()
    for key,target,name,wrapper in bindings():
        old=getattr(target,name)
        if expected is not None and function_version(old)!=expected[key]:raise RuntimeError('运行版本变化：'+key)
        prior=types.FunctionType(old.__code__,old.__globals__,old.__name__,old.__defaults__,old.__closure__)
        prior.__kwdefaults__=old.__kwdefaults__;prior.__annotations__=old.__annotations__
        BASE[key]=prior
        fresh=types.FunctionType(wrapper.__code__,old.__globals__,old.__name__,old.__defaults__)
        fresh.__kwdefaults__=old.__kwdefaults__;fresh.__annotations__=old.__annotations__
        gid=id(old.__globals__)
        if gid not in globals_seen:
            globals_seen.add(gid);ns=old.__globals__;old_bridge=ns.get('_acp_bridge')
            def check(ns=ns,old_bridge=old_bridge):
                if ns.get('_acp_bridge') is not old_bridge:raise RuntimeError('ACP适配已经改变')
            def apply(ns=ns):ns['_acp_bridge']=module
            # 已进入适配函数的旧请求仍需该对象收尾；撤回只恢复函数，不删除依赖。
            steps.append(Step('挂接ACP兼容对象 '+old.__module__,check,apply,lambda:None))
        steps.append(replace_function(old,fresh,function_version(old)))
    return steps


def native_drivers():
    """正在跑的反重力驱动：ssh 门卫和人设卡接口按进程认会话时和 Claude 驱动（chat.LIVE）一起查（server.py 设的 sshgw.drivers、personas.drivers，chat.driver_of 认 cli_pid）。"""
    return [d for d in list(DRIVERS.values()) if d.alive]


def seed_known():
    ACCOUNT_NAMES.update(a['label'] for a in ag.pool().values())
    for p in (ag.ROOT/'sessions').glob('*/meta.json'):
        meta=json.loads(p.read_text())
        if meta.get('viewer_account'):KNOWN.add(meta['id'])


def install(app):
    global INSTALLED
    if INSTALLED or not ag.enabled():return
    seed_known()
    for step in make_steps():step.check();step.apply()
    from ops.live_updates import add_routes
    add_routes(app,router.routes).apply()   # 复用现成路由登记，必须在根静态挂载之前
    if USE_PRINT:   # 反重力号的额度（agy -p /quota）挂进额度接口和「刷新额度」（ACP 驱动没有这条路）
        from accounts import routes as acct_routes
        if quota_extra not in acct_routes.QUOTA_EXTRA:acct_routes.QUOTA_EXTRA.append(quota_extra)
        if ag.quota_refresh not in acct_routes.REFRESH_EXTRA:acct_routes.REFRESH_EXTRA.append(ag.quota_refresh)
    INSTALLED=True


def start_background():
    """原生接入的后台活，服务起来以后在事件循环里调（server.py 的 lifespan）：清点 agy 派出的子代理会话、补记它们的用量（agy_print.start_children），
    核对 Ultra 号选的档位（accounts/agy_scale.py）。"""
    if ag.enabled() and USE_PRINT:
        from convo import timers
        from accounts import agy_scale
        agy_print.start_children()
        timers.start()
        agy_scale.start()


def quota_extra(q,me):
    """/api/quota 拼好以后补上 agyQuota（号名 → 读数，antigravity.quota_view），前端账号表照它给反重力号画两组。"""
    rows={r['label']:r for r in ag.pool().values()}
    q['agyQuota']={name:value for name,value in ag.quota_view().items() if name in rows and me is not None and not hidden_from(me,name) and native_visible(rows[name],me)}
    from accounts import agy_pool
    agy_pool.decorate_view(q['agyQuota'],me)   # 别人在池里订下的算用掉（hold）、自己的蓝（mine）、能按池预定（reserve）


# 选驱动。放在最后：agy_print 要用上面定义好的 KNOWN、append、default_for、model_known 等（先导入本模块再导入它）。
from convo import agy_print  # noqa: E402
USE_PRINT = True   # True：非交互模式（agy -p）；False：回到原来的 ACP 驱动。账号、记录、网页都不用动


def use_print(on):
    global Driver, MODES, USE_PRINT
    USE_PRINT = on
    Driver = agy_print.PrintDriver if on else AcpDriver
    MODES = agy_print.MODES if on else ACP_MODES


use_print(USE_PRINT)
