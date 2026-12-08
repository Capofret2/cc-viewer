"""网页文本收件箱：只在本实例事件循环内改队列，照旧走 say_in 的权限、额度和发送路径。"""
import asyncio
import hashlib
from collections import OrderedDict, deque
from fastapi import HTTPException


class Rebatch(Exception):
    """最后一次检查后又到了同批输入；还没向驱动投递。"""


RECHECK_MIN = 2.0
RECHECK_MAX = 30.0


def advance(driver):
    event = getattr(driver, '_web_fifo_event', None)
    if event is not None:
        event.set()
        driver._web_fifo_event = asyncio.Event()


def plain(body):
    return (not body.files and not body.images and not body.staged and bool(body.text.strip())
            and not body.text.lstrip().startswith(('/', '!', '<')))


def fingerprint(body):
    return hashlib.sha256(body.model_dump_json().encode()).digest()


def accept(api, tid, body, me):
    tab = api.used_tab(tid, me)
    if not body.text.strip() and not body.images and not body.files and not body.staged:
        raise HTTPException(400, '请输入内容')
    if not body.nonce or len(body.nonce) > 160:
        raise HTTPException(400, '消息编号无效')
    from convo import delivery
    delivery.refuse_sealed(body.nonce)   # 核对时确认没收到、已封存的编号：晚到的原请求不能再落地
    if not hasattr(tab, '_web_fifo'):
        tab._web_fifo, tab._web_seen, tab._web_task = deque(), OrderedDict(), None
    # 同一标签、用户、内容才认同一请求。网络结果不明不自动重投。
    key = body.nonce
    proof = (me.name, fingerprint(body))
    if key in tab._web_seen:
        if tab._web_seen[key] != proof:
            raise HTTPException(409, '消息编号已被另一条提交使用')
        return {'queued': True, 'nonce': key}
    if len(tab._web_fifo) + len((getattr(tab,'_fifo_attempt',None) or {}).get('rows',())) >= 96:
        raise HTTPException(429, '此会话已有96条消息等候交付，本条没有入队')
    group = api.groupchat.root_of(tab.sid)
    ordinary = plain(body) and not group
    d = tab.driver
    if d is not None and d.running and ordinary:
        if getattr(d, '_web_fifo_event', None) is None:
            d._web_fifo_event = asyncio.Event()
        boundary = d._web_fifo_event
    else:
        boundary = None
    tab.live.accept(key, [body.text], len(body.images or []), tab.session)
    if not hasattr(tab, '_input_runs'): tab._input_runs = {}
    tab._input_runs[key] = getattr(d, '_live_run', None)
    tab._web_seen[key] = proof
    while len(tab._web_seen) > 2048: tab._input_runs.pop(tab._web_seen.popitem(last=False)[0], None)
    tab._web_fifo.append((body, me, tab.stops, ordinary, d, boundary, group, tab.account))
    if getattr(tab,'_quota_wake',None) is not None:
        tab.live.receipt(key, 'capacity_wait')
        tab._quota_wake.set()
    if tab._web_task is None or tab._web_task.done():
        tab._web_task = asyncio.create_task(drain(api, tab))
    api.notify_live(tab)
    return {'queued': True, 'nonce': key}


async def drain(api, tab):
    q = tab._web_fifo
    delay = RECHECK_MIN
    held_head = None
    while q:
        head = q[0]
        body, me, stops, ordinary, driver, boundary, group, account = head
        batch = []
        try:
            if held_head == body.nonce and ordinary and tab.stops == stops and api.users.owner_of(tab.sid) == me.name:
                # 用户等待期间手动选了可用账号：继续用明确选中的新号，不能退掉旧话让新话先发。
                # 只迁移本人这段连续文字，下面重新鉴权、检查付款、以新模型和整批字节数核对。
                if tab.account != account or driver is not tab.driver:
                    if api.used_tab(tab.id, me) is not tab: raise HTTPException(409,'会话已经更换')
                    for i,row in enumerate(q):
                        if not row[3] or row[1].name != me.name or row[2] != stops or row[6] != group: break
                        q[i] = (*row[:4],tab.driver,None,row[6],tab.account)
                    continue
            # 忙时等主对话的回复/工具结果边界；不让后台任务通知、心跳或子代理提前拆批。
            if ordinary and boundary is None and tab.driver and tab.driver.running:
                driver = tab.driver
                if getattr(driver, '_web_fifo_event', None) is None: driver._web_fifo_event = asyncio.Event()
                boundary = driver._web_fifo_event
            while (boundary is not None and not boundary.is_set() and tab.stops == stops
                   and not getattr(tab,'_input_cut',None) and tab.driver is driver and driver.running and not driver.blocked):
                try: await asyncio.wait_for(boundary.wait(), .5)
                except asyncio.TimeoutError: pass
            # 回复/工具边界只表示能交新话，不证明上一批已被 CLI 从输入队列取走。
            # 同一进程、同一打断代次必须见到上一批的正式记录，才能再交一批。
            prev = getattr(tab, '_fifo_previous', None)
            birth = getattr(tab.live, '_fifo_birth', None)
            if prev is None and birth:
                prev = tab._fifo_previous = (birth, tab.driver, stops)
                tab.live._fifo_birth = None
            waited = False
            if prev and prev[1] is tab.driver and prev[2] == stops:
                prior = prev[0]
                def proof():
                    s = tab.session
                    s.poll()  # 断线、没有网页订阅时也能跟到正式记录；在线程里读。
                    with s.lock:
                        tab.live.records(s)
                        with tab.live.lock:
                            return tab.live.receipts.get(prior, {}).get('state') in ('recorded','rejected','routed')
                next_check = asyncio.get_running_loop().time() + .5
                while tab.stops == stops and tab.driver is prev[1] and not getattr(tab,'_input_cut',None):
                    with tab.live.lock:
                        ready = tab.live.receipts.get(prior, {}).get('state') in ('recorded','rejected','routed')
                    if ready: break
                    if prev[1] is not None and not prev[1].alive: break  # 已退出的 CLI 不再合并输入。
                    now = asyncio.get_running_loop().time()
                    if now >= next_check:
                        if await asyncio.to_thread(proof): break
                        next_check = asyncio.get_running_loop().time() + 2
                    # 未确认不自动重发、不按超时丢掉排队内容。停止仍按 stops 取消。
                    waited = True
                    await asyncio.sleep(.25)
            if not q or q[0] is not head: continue  # 强制停旧驱动后、或者队首被用户取消了，重新取保留的输入。
            gate = getattr(tab,'_input_cut',None)
            if gate:
                await gate['done'].wait()
                continue  # 重新核权限、轮次与上一批凭据；不沿用等待之前的决定。
            batch.append(q.popleft())
            def can_extend():
                return bool(ordinary and q and q[0][3] and q[0][1].name == me.name and q[0][2] == stops
                            and (q[0][4] is None or q[0][4] is driver) and q[0][6] == group and q[0][7] == account)
            if ordinary:
                while can_extend():
                    batch.append(q.popleft())
            if tab.stops != stops: raise HTTPException(409, api.STOPPED_TEXT)
            if api.used_tab(tab.id, me) is not tab or tab.account != account or api.groupchat.root_of(tab.sid) != group:
                raise HTTPException(409, '会话或账号已经改变，本批未交付')
            if ordinary and driver is not None and tab.driver is not driver:
                raise HTTPException(409, '接收插话的会话进程已更换，本批未交付')
            if len(batch) > 1:
                ids = tuple(row[0].nonce for row in batch)
                # 同一次 SDK 输入；每次点击仍有独立收据，落地只认这次输入的 UUID。
                with tab.live.lock:
                    uid = tab.live.messages[ids[0]]['uuid']
                    tab.live.messages[ids[0]]['also'] = ids[1:]
                    for n in ids[1:]:
                        tab.live.messages[n]['uuid'] = uid
                        tab.live.receipts[n]['uuid'] = uid
                body = body.model_copy(update={'text': '\n'.join(x[0].text for x in batch)})
            def switched(old, to):
                nonlocal account, driver
                if old != account: return
                previous = driver
                account, driver = to, tab.driver
                def moved(row):
                    if row[7] == old and row[4] in (None, previous) and row[2] == stops and row[1].name == me.name:
                        return (*row[:4], driver, None, row[6], to)
                    return row
                batch[:] = [moved(row) for row in batch]
                for i in range(len(q)): q[i] = moved(q[i])
            tab._fifo_attempt = {'rows':batch,'nonce':body.nonce,'can_extend':can_extend,'switched':switched,
                                'safe_wait':not group and not body.staged}
            try:
                try:
                    result = await api.say_in(tab.id, body.model_copy(), me)  # 附件说明只加到本次交付的副本。
                except HTTPException as exc:
                    # 账号尚未登记时 prepare_speak 先自动挑号。只有这个已知的“无候选”在发送之前。
                    if group or body.staged or exc.status_code != 409 or exc.detail != api.NO_ACCOUNT: raise
                    result = {'preSend':'capacity'}
            finally:
                tab._fifo_attempt = None
            if result.get('preSend') in ('capacity','regroup'):
                from convo.live import message_uuid
                with tab.live.lock:
                    for row in batch:
                        n = row[0].nonce; msg = tab.live.messages[n]
                        msg.pop('also',None); msg['uuid'] = message_uuid(n)
                        tab.live.receipts[n]['uuid'] = msg['uuid']
                q.extendleft(reversed(batch))
                if result['preSend']=='regroup': continue
                held_head = body.nonce
                for row in q: tab.live.receipt(row[0].nonce,'capacity_wait')
                api.notify_live(tab)
                wake = tab._quota_wake = asyncio.Event()
                try:
                    # 新输入可以唤醒，但不容许一次连点触发几十轮全账号重查。
                    await asyncio.sleep(RECHECK_MIN)
                    if not wake.is_set() and delay > RECHECK_MIN:
                        try: await asyncio.wait_for(wake.wait(), delay-RECHECK_MIN)
                        except asyncio.TimeoutError: pass
                finally: tab._quota_wake = None
                delay = min(RECHECK_MAX,delay*2)
                continue
            held_head = None
            delay = RECHECK_MIN
            tab._fifo_previous = (body.nonce, tab.driver, stops)
            tab.live._fifo_birth = None
            if result.get('qunHere') is False:
                tab.live.receipt(body.nonce, 'routed')
        except Exception as e:
            why = str(getattr(e, 'detail', e)) or type(e).__name__
            # 出错时队首可能已经被用户取消（convo/delivery.py 的 cancel）：只退回还在队首的那条，空队列不能再取
            if not batch and q and q[0] is head: batch.append(q.popleft())
            for row in batch:tab.live.receipt(row[0].nonce, 'rejected', why)
            api.notify_live(tab)
            if not isinstance(e, HTTPException):print(f'网页排队交付失败：{type(e).__name__}: {why}', flush=True)
