"""指定旧执行轮次的中断。只唤醒已经进入普通网页收件箱的输入，不重放已交付的话。"""
import asyncio
from fastapi import APIRouter, Depends, HTTPException
from core.web import who, full_only, used_tab
from ledger.users import Who
from core.push import notify_live
from convo import web_fifo

router = APIRouter()


def recover(tab, me):
    # 私有输入不能进公共 live/SSE。只在本人经鉴权的恢复请求里返回。
    if not me.name: return []
    seen = getattr(tab, '_web_seen', {})
    live = tab.live
    with live.lock:
        return [dict(nonce=n, text='\n'.join(msg['texts']), state=rec['state'], error=rec.get('why',''),
                     uuid=rec.get('uuid'), run=getattr(tab, '_input_runs', {}).get(n), images=msg.get('images', 0))
                for n, msg in getattr(live,'messages',{}).items()
                if seen.get(n, (None,))[0] == me.name and (rec:=live.receipts.get(n))
                and rec['state'] not in ('recorded','routed')
                and (n in getattr(tab,'_input_runs',{}) or rec.get('why')=='已中断，这句话没有发出')]


@router.post('/api/tabs/{tid}/stop-for-input', dependencies=[Depends(full_only)])
async def stop_for_input(tid: str, body: dict, me: Who = Depends(who)):
    from convo import routes as api
    tab = used_tab(tid,me)
    run, epoch = body.get('run'), body.get('epoch')
    if not isinstance(run,str) or not run or epoch != tab.live.epoch:
        raise HTTPException(409,'会话状态已改变，没有打断其他轮次')
    ns=body.get('nonces')
    if not isinstance(ns,list) or not 1<=len(ns)<=96 or not all(isinstance(n,str) and n.startswith('fifo1.') for n in ns):
        raise HTTPException(400,'缺少需要保留的插话编号')
    if not me.name: raise HTTPException(403,'请先登录')
    supplied = body.get('inputs') or {}
    if not isinstance(supplied,dict): raise HTTPException(400,'插话数据不正确')
    seen=getattr(tab,'_web_seen',{}); missing=[]
    for n in ns:
        if n in seen:
            if seen[n][0] != me.name: raise HTTPException(403,'不能操作他人的插话')
            if n in supplied and (not isinstance(supplied[n],str) or seen[n][1]!=web_fifo.fingerprint(api.Say(nonce=n,text=supplied[n]))):
                raise HTTPException(409,'提交内容与已收插话不符')
        elif isinstance(supplied.get(n),str) and supplied[n].strip():
            missing.append(api.Say(nonce=n,text=supplied[n]))
        else: raise HTTPException(409,'插话尚未确认接收，未中断或重发')
    if missing and (not tab.driver or getattr(tab.driver,'_live_run',None)!=run):
        raise HTTPException(409,'执行轮次已改变；未确认的插话没有重发')
    if len(getattr(tab,'_web_fifo',()))+len(missing)>96:raise HTTPException(429,'收件箱已满，原文保留')
    # 同一事件循环内完成收件和设置中断闸门；并发的常规 /say 使用同一编号去重。
    for item in missing:web_fifo.accept(api,tid,item,me)
    if any(getattr(tab,'_web_seen',{}).get(n,(None,))[0]!=me.name for n in ns):
        raise HTTPException(409,'插话尚未确认接收，未中断或重发')
    with tab.live.lock:
        if any(tab.live.receipts.get(n,{}).get('state')=='rejected' for n in ns):
            raise HTTPException(409,'插话已退回，请核对原文；没有重新发送')
    d=tab.driver
    if any(getattr(tab,'_input_runs',{}).get(n) not in (None,run) for n in ns):
        return {'ok':True,'previousEnded':True}
    if not d or not d.turn or getattr(d,'_live_run',None)!=run:
        return {'ok':True,'previousEnded':True}  # 迟到点击不对新一轮执行 interrupt。
    pending={row[0].nonce for row in getattr(tab,'_web_fifo',())}
    if not any(n in pending for n in ns):
        return {'ok':True,'inDelivery':True}  # 已进入交付区；不撤回、不猜测重发。
    if not d.inbox.empty():
        raise HTTPException(409,'另有消息正在交接，未清空队列；插话已保留')
    gate=getattr(tab,'_input_cut',None)
    if gate:
        if gate['driver'] is not d or gate['run']!=run: raise HTTPException(409,'上一项中断仍在收尾')
        if body.get('force') is True and not gate.get('forcing'):
            # 强制也只针对同一旧轮；保留还未交付的网页输入。旧驱动退出后重新走完整发话检查。
            gate['forcing']=True
            try:
                await api.force_stop(tab)
                for i,row in enumerate(tab._web_fifo):
                    if row[4] is d: tab._web_fifo[i]=(*row[:4],None,None,*row[6:])
            finally:
                gate['forcing']=False
                if tab.driver is not d:
                    if tab._input_cut is gate: tab._input_cut=None
                    gate['done'].set()
        return {'ok':True,'stopping':True}
    gate={'driver':d,'run':run,'done':asyncio.Event(),'results':d.results}
    tab._input_cut=gate
    # 先拦住消费者，再让 CLI 停旧轮；不增加 stops，也不调用会清空网页收件箱的旧路径。
    async def cut():
        try:
            if tab.driver is not d or getattr(d,'_live_run',None)!=run or not d.turn: return
            if not d.inbox.empty(): raise RuntimeError('消息正在进入客户端')
            await d.interrupt()
            # SDK 接受 interrupt 不等于旧任务已经结束；保留输入直到结果或旧驱动退出。
            while tab.driver is d and d.alive and d.results==gate['results'] and d.turn and getattr(d,'_live_run',None)==run:
                await asyncio.sleep(.05)
        except Exception as exc:
            tab._input_cut_error = '旧任务中断失败，插话仍在队列中。'
            print(f'会话 {tab.sid} 优先中断失败：{type(exc).__name__}',flush=True)
        finally:
            while gate.get('forcing'): await asyncio.sleep(.05)
            if getattr(tab,'_input_cut',None) is gate: tab._input_cut=None
            gate['done'].set();notify_live(tab)
    tab._input_cut_error='';gate['task']=asyncio.create_task(cut());return {'ok':True,'stopping':True}
