"""网页消息的交付凭据：送达未知的气泡靠它安全地核对、重发、取消。
要分清三件事：查看器从没收下、收下了还在排队、已经交给 Claude Code。前两件内存里看得到（web_fifo 的收件表、live 的回执），
可服务重启以后内存全没了，「没找到」就分不清是没收到还是交出去了。所以交给 CLI 之前先在数据目录记一笔（预写），
重启后照它认出「交出去过」，这种只能如实说无法确认，不给重发。
确认没收到的编号当场封存（也记进这份文件）：晚到的原请求、旧标签对象上还没跑完的交付都会被拒收，
前端换新编号重发才不会出现两条。封存和核对在同一拍里做完（事件循环上不让出），中间插不进别的请求。"""
import json
import os
import threading
import time
from collections import OrderedDict

from fastapi import HTTPException

from core.instance import DATA
from convo.live import message_uuid

PATH = DATA / 'delivery_journal.jsonl'
KEEP_DAYS = 7          # 压缩时留几天：更早的编号没有凭据可查，只能答「无法确认」
COMPACT_AT = 20000     # 行数到这么多就压一次
MARGIN = 600           # 浏览器和服务器的钟可能差几分钟：发出时刻离凭据起点不到这么久的，也当作凭据之外
SEALED = '这条消息已确认没有送达并已收回，请重新发送'

_lock = threading.RLock()
_state = None          # {'idx': {编号: 行}, 'floor': 凭据从哪一刻起完整, 'n': 行数}
born = OrderedDict()   # 新建会话的首句编号 → (用户, Birth)：Birth 建完就从 births 里撤了，这里多留一阵


def _append(row):
    with PATH.open('a', encoding='utf-8') as f:
        f.write(json.dumps(row, ensure_ascii=False) + '\n')


def _load():
    """读不出来就抛 OSError：取不到不能当成没有，核对接口照实报错，不能答「没交出去过」。"""
    global _state
    with _lock:
        if _state is not None:
            return _state
        idx, floor, n = {}, None, 0
        try:
            with PATH.open(encoding='utf-8') as f:
                for line in f:
                    n += 1
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue   # 断电截掉的半行只丢这一行
                    if 'start' in r:
                        floor = r['start'] if floor is None else floor
                        continue
                    for x in r.get('n', ()):
                        idx[x] = r
        except FileNotFoundError:
            pass
        if floor is None:
            # 第一次启用，或者开头那行坏了：从现在起才算完整，之前发的一律答无法确认
            floor = time.time()
            _append({'start': floor})
            n += 1
        _state = {'idx': idx, 'floor': floor, 'n': n}
        return _state


def _compact(st):
    cut = time.time() - KEEP_DAYS * 86400
    rows = {id(r): r for r in st['idx'].values() if r.get('t', 0) >= cut}
    floor = max(st['floor'], cut)
    tmp = PATH.with_name(PATH.name + '.tmp')
    with tmp.open('w', encoding='utf-8') as f:
        f.write(json.dumps({'start': floor}) + '\n')
        for r in sorted(rows.values(), key=lambda r: r.get('t', 0)):
            f.write(json.dumps(r, ensure_ascii=False) + '\n')
    os.replace(tmp, PATH)
    st.update(idx={x: r for r in rows.values() for x in r['n']}, floor=floor, n=len(rows) + 1)


def _write(row):
    st = _load()
    with _lock:
        _append(row)
        for x in row['n']:
            st['idx'][x] = row
        st['n'] += 1
        if st['n'] > COMPACT_AT:
            try:
                _compact(st)
            except OSError as e:   # 压不成不影响这一笔已经写下
                print(f'交付凭据压缩失败：{e}', flush=True)


def sealed(nonce):
    if not nonce:
        return False
    try:
        r = _load()['idx'].get(nonce)
    except OSError:
        return False   # 读不出凭据时不拦收件：收下的仍有内存收件表保证同编号不重复
    return bool(r and r['k'] == 'seal')


def refuse_sealed(nonce):
    if sealed(nonce):
        raise HTTPException(409, SEALED)


def handing(sid, nonces, uid, who=None, birth=False):
    """交给 CLI 之前调用（预写）。写不进去就不交：没有凭据的交付，重启后会被误判成「没收到」而重发出第二条。"""
    nonces = [n for n in nonces if n]
    if not nonces:
        return
    for n in nonces:
        if sealed(n):
            raise HTTPException(409, SEALED)
    try:
        _write({'k': 'birth' if birth else 'handed', 'n': nonces, 'u': uid, 'sid': sid, 't': time.time(),
                **({'who': who} if who else {})})
    except OSError as e:
        raise HTTPException(503, f'交付凭据写不进数据目录（{e}），这条没有交出，可以重新发送') from None


def remember_birth(nonce, who, b):
    if not nonce:
        return
    born[nonce] = (who, b)
    while len(born) > 512:
        born.popitem(last=False)


def _record_of(session, uids):
    """调用方已经 poll 过并持有记录锁。合批的输入在记录里是另一条的编号（queued_command 的别名），一并认。"""
    aliases = getattr(session, '_queued_sources', None)
    for uid in uids:
        if not uid:
            continue
        if uid in session.seq_of:
            return uid
        if aliases and aliases[0] == session.gen and (alias := aliases[1].get(uid)) and alias in session.seq_of:
            return uid
    return None


def _record_keys(session, uid):
    """CLI 插话附件的外层编号会变；把解析器确认的真实记录键一并交回网页。"""
    record_uid = uid
    pos = session.seq_of.get(uid)
    if pos is None:
        aliases = getattr(session, '_queued_sources', None)
        record_uid = aliases[1].get(uid) if aliases and aliases[0] == session.gen else None
        pos = session.seq_of.get(record_uid) if record_uid else None
    keys = []
    while pos is not None and pos < len(session.items):
        item = session.items[pos]
        key = item.get('recordKey', '')
        if item.get('dup') or not key.startswith(record_uid + ':'):
            break
        keys.append(key)
        pos += 1
    return keys


def _verdict(st, nonce, since, seal, who):
    """记录、内存里都没有它时的结论：交出去过的不能重发；凭据起点之前发的无法确认；其余确认没收到（可封存）。"""
    j = st['idx'].get(nonce)
    if j and j['k'] == 'seal':
        return {'state': 'sealed'}
    if j:
        return {'state': 'lost', 'why': '已交给 Claude Code，但会话记录里没有这条，无法确认对方是否收到'}
    if not isinstance(since, (int, float)) or since / 1000 < st['floor'] + MARGIN:
        return {'state': 'unprovable', 'why': '这条发出时服务器还没有记交付凭据，无法确认是否送达'}
    if seal:
        _write({'k': 'seal', 'n': [nonce], 't': time.time(), **({'who': who} if who else {})})
        return {'state': 'sealed'}
    return {'state': 'absent'}


def check_tab(tab, me, rows, seal):
    """在事件循环上一口气做完，不 await：查到「没收到」和封存之间插不进同编号的收件。调用方先在线程里 poll 过记录。"""
    st = _load()
    out = {}
    q = getattr(tab, '_web_fifo', None) or ()
    queued = {r[0].nonce: r for r in q}
    attempt = getattr(tab, '_fifo_attempt', None) or {}
    delivering = {r[0].nonce for r in attempt.get('rows', ())}
    seen = getattr(tab, '_web_seen', {})
    live, s = tab.live, tab.session
    for row in rows:
        n = row.get('nonce')
        if not isinstance(n, str) or not n or len(n) > 160:
            continue
        with live.lock:
            rec = dict(live.receipts.get(n) or {})
            msg = (getattr(live, 'messages', {}) or {}).get(n)
        if n in queued:
            out[n] = {'state': rec.get('state') or 'accepted', 'queued': True,
                      'cancel': queued[n][1].name == me.name}
            continue
        if n in delivering:
            out[n] = {'state': rec.get('state') or 'accepted', 'delivering': True}
            continue
        if rec.get('state') and rec['state'] != 'unknown':
            out[n] = {k: rec[k] for k in ('state', 'why', 'uuid', 'records') if k in rec}
            continue
        j = st['idx'].get(n)
        uids = [message_uuid(n), row.get('uuid') if isinstance(row.get('uuid'), str) else None,
                (msg or {}).get('uuid'), j and j.get('u')]
        hit = _record_of(s, uids)   # 只查字典；记录已在线程里读到最新，这里不拿记录锁，免得在事件循环上等解析
        if hit:
            out[n] = {'state': 'recorded', 'uuid': hit, 'records': [_record_keys(s, hit)]}
            continue
        if msg is not None or n in seen:
            out[n] = {'state': 'unknown', 'why': '查看器收下过这条，但它的交付结果已经过期，无法确认'}
            continue
        out[n] = _verdict(st, n, row.get('since'), seal, me.name)
    return out


def check_birth(births, me, nonce, since, seal):
    """新建会话的首句：建会话的请求超时了，不知道服务器有没有建。还在建、建成了的照实说；查不到才能重发。"""
    st = _load()
    hit = born.get(nonce)
    b = hit[1] if hit and hit[0] == me.name else next(
        (x for x in births.values() if getattr(x.body, 'nonce', None) == nonce and x.me.name == me.name), None)
    if b is not None:
        if b.born:
            return {'state': 'born', 'born': b.born}
        if b.error:
            j = st['idx'].get(nonce)
            if j:   # 已经交给了 CLI 才失败：会话可能照样写出来了
                return {'state': 'lost', 'sid': j.get('sid'), 'why': f'新会话没确认建成（{b.error}），但第一句已经交给了 Claude Code'}
            return {'state': 'rejected', 'why': b.error}
        return {'state': 'birthing', 'id': b.id}
    j = st['idx'].get(nonce)
    if j and j['k'] == 'birth':
        if j.get('who') and j['who'] != me.name:
            return {'state': 'unknown', 'why': '无法确认'}
        return {'state': 'lost', 'sid': j.get('sid'), 'why': '第一句已经交给了 Claude Code，新会话可能已经建出来'}
    return _verdict(st, nonce, since, seal, me.name)


def cancel(api, tab, me, nonce):
    """只取消还在排队、没开始交付的。开始交付以后就如实说取消不了，不假装撤回。"""
    q = getattr(tab, '_web_fifo', None)
    for row in list(q or ()):
        if row[0].nonce == nonce:
            if row[1].name != me.name:
                raise HTTPException(403, '只能取消自己发的消息')
            q.remove(row)
            tab.live.receipt(nonce, 'rejected', '已取消发送')
            api.notify_live(tab)
            return {'cancelled': True}
    with tab.live.lock:
        rec = dict(tab.live.receipts.get(nonce) or {})
    state = rec.get('state')
    if state == 'rejected':
        return {'cancelled': True, 'state': state, 'why': rec.get('why', '')}
    why = {'recorded': '这条已经送达，无法取消', 'handed': '这条已经交给 Claude，无法取消'}.get(
        state, '这条已经开始交付，无法取消' if state else '没有找到这条排队中的消息，无法取消')
    return {'cancelled': False, 'state': state, 'why': why}
