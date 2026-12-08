"""运行事实的轻量快照：不读记录、不算账；记录同步不能阻塞执行状态。
代次属于标签对象，轮次属于驱动；接口、推送、补拉共享同一版本。
"""
import asyncio
import copy
import time
import json
import threading
import uuid


def message_uuid(nonce):
    """沿用SDK流式用户消息的uuid字段；不改正文，重试仍为同一消息。"""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'cc-viewer-message:' + nonce))


class LiveState:
    def __init__(self):
        self.epoch = uuid.uuid4().hex
        self.version = 0
        self.key = None
        self.receipts = {}
        self.lock = threading.RLock()
        self.run = None
        self.frame = None
        self.captured = 0
        self._mut = 0

    def receipt(self, nonce, state, why=''):
        if not nonce:
            return
        with self.lock:
            before = self.receipts.get(nonce, {})
            if before.get('state') in ('recorded', 'rejected'): return
            self.receipts[nonce] = {**before, 'state': state, **({'why': why} if why else {})}
            self._mut = getattr(self, '_mut', 0) + 1
            # 仅保留用于近期重连的回执；遗失的回执不被解释为发送失败。
            for sibling in getattr(self, 'messages', {}).get(nonce, {}).get('also', ()):
                peer = self.receipts.get(sibling)
                if peer and peer.get('state') not in ('recorded', 'rejected'):
                    self.receipts[sibling] = {**peer, 'state': state, **({'why': why} if why else {})}
            while len(self.receipts) > 128:
                self.receipts.pop(next(iter(self.receipts)))

    def _recovery(self):
        # 老进程中的对象也能接上；重启后由记录重新确认。
        if not hasattr(self, 'drafts'):
            self.drafts, self.messages, self.claimed = {}, {}, {}

    def accept(self, nonce, texts, images, session):
        if not nonce:
            return
        with self.lock:
            self._recovery()
            if nonce not in self.messages:
                self.messages[nonce] = {'texts': [t.strip() for t in texts if t.strip()] or [''],
                    'images': images, 'uuid': message_uuid(nonce)}
            if nonce.startswith('birth2.'):
                self._fifo_birth = nonce
            self.receipt(nonce, 'accepted')
            self.receipts[nonce].update(bound=True, uuid=self.messages[nonce].get('uuid'))
            self._mut = getattr(self, '_mut', 0) + 1

    def draft(self, data, run=None):
        """保存可重取的正文与作废证据；不碰记录文件。"""
        with self.lock:
            self._recovery()
            mid = data.get('mid')
            if not mid:
                return
            old = self.drafts.get(mid, {})
            row = {**old, 'run': run or old.get('run'), 'state': old.get('state', 'writing')}
            if data.get('drop'):
                row.update(state='dropped', blocks=[])
            elif row['state'] != 'dropped':
                if 'blocks' in data:
                    row['blocks'] = list(data['blocks'])
                    row['parts'] = len(data['blocks'])
                for k in ('model', 'effort'):
                    if data.get(k): row[k] = data[k]
                if data.get('complete'): row['state'] = 'complete'
            self.drafts[mid] = row
            self._mut = getattr(self, '_mut', 0) + 1
            terminal = [k for k,v in self.drafts.items() if v['state'] in ('landed', 'dropped')]
            for k in terminal[:-128]: self.drafts.pop(k, None)

    def records(self, session):
        """调用方持记录锁；用户消息按解析器现有的 UUID 首条位置认领，不遍历会话历史。"""
        with self.lock:
            self._recovery()
            items = session.items
            size = len(items)
            for nonce, msg in self.messages.items():
                state = self.receipts.get(nonce, {}).get('state')
                if state in ('recorded', 'rejected'):
                    continue
                uid = msg.get('uuid')
                if not uid:
                    if state != 'unknown':
                        self.receipts[nonce] = {'state': 'unknown', 'bound': True}
                        self._mut = getattr(self, '_mut', 0) + 1
                    continue
                record_uid = uid
                pos = session.seq_of.get(uid)
                if pos is None:
                    aliases = getattr(session, '_queued_sources', None)
                    record_uid = aliases[1].get(uid) if aliases and aliases[0] == session.gen else None
                    pos = session.seq_of.get(record_uid) if record_uid else None
                    if pos is None:
                        continue
                # 一条原始记录的文字、命令、附件由 ingest 连续加入；之后重复追加的行带 dup。
                keys, shots, prefix = [], 0, record_uid + ':'
                while pos < size:
                    it = items[pos]
                    key = it.get('recordKey', '')
                    if it.get('dup') or not key.startswith(prefix):
                        break
                    keys.append(key)
                    shots += bool(it.get('image'))
                    pos += 1
                if keys and shots >= msg.get('images', 0):
                    self.receipts[nonce] = {'state': 'recorded', 'bound': True, 'uuid': uid,
                                            'records': [keys for _ in msg['texts']]}
                    self._mut = getattr(self, '_mut', 0) + 1
            for nonce in list(self.messages)[:-128]:
                self.messages.pop(nonce)

            complete = [(mid, row) for mid, row in self.drafts.items() if row['state'] == 'complete']
            if not complete:
                return
            # 回复编号和行 UUID 不同。每代只累计非重复正文块的数量，不保留正文。
            # 首次从末尾起（刚完成的回复通常在此）；已有长记录分批回看，不在一次推送里扫全表。
            cache = getattr(session, '_live_text_counts', None)
            if cache is None or cache[0] != session.gen or size < cache[2]:
                cache = session._live_text_counts = [session.gen, size, size, {}]
            _, lo, hi, counts = cache
            end = min(size, hi + 256)
            begin = max(0, lo - (256 - (end - hi)))
            for left, right in ((hi, end), (begin, lo)):
                for i in range(left, right):
                    it = items[i]
                    if it.get('kind') == 'text' and not it.get('thought') and not it.get('dup'):
                        mid = it.get('mid')
                        if mid:
                            counts[mid] = counts.get(mid, 0) + 1
            cache[1], cache[2] = begin, end
            for mid, row in complete:
                if counts.get(mid, 0) >= row.get('parts', 1):
                    row.update(state='landed', blocks=[])
                    self._mut = getattr(self, '_mut', 0) + 1

    def recovery(self, tab):
        with self.lock:
            self._recovery()
            frames=[]
            for mid, row in self.drafts.items():
                if row['state'] in ('writing','complete'):
                    frames.append({'mid':mid, 'parts':[{'k':k,'at':0,'add':text} for k,text in row.get('blocks',[])],
                        **{k:row[k] for k in ('model','effort') if row.get(k)}})
            return {'live':self.read(tab), 'drafts':frames}

    def _sync(self, tab):
        self._recovery()
        d, prep = tab.driver, tab.prep
        running = bool(d and d.running) or bool(prep)
        phase = ({'kind': prep['kind'], 'step': prep.get('step'),
                  'age': round(time.monotonic() - prep['t0'], 1)} if prep else d.status() if d else None)
        if d and getattr(d, '_live_run', None):
            self.run = d._live_run
        chat_err = d.error if d else ''
        results = d.results if d else 0
        run_id = None if prep else self.run
        rejected, switched = tab.rejected, tab.switched
        ph = {k: v for k, v in (phase or {}).items() if k not in ('age', 'quiet', 'rxQuiet')}
        mut = getattr(self, '_mut', 0)
        settled = mut == getattr(self, '_settled_mut', -1) and getattr(self, '_settled_ok', False)
        if not settled:
            replies = {mid: {k: row[k] for k in ('state', 'parts', 'run') if k in row} for mid, row in self.drafts.items()}
            settled = (all(v.get('state') in ('recorded', 'rejected') for v in self.receipts.values())
                       and all(v.get('state') in ('landed', 'dropped') for v in self.drafts.values()))
            self._settled_ok = settled
            if settled:
                self._settled_mut = mut
                self._settled_replies = replies
                self._settled_blobs = (json.dumps(self.receipts, sort_keys=True, ensure_ascii=False),
                                       json.dumps(replies, sort_keys=True, ensure_ascii=False))
        else:
            replies = self._settled_replies
        idle_ok = settled and not ph and rejected is None and switched is None
        sig = (mut, running, chat_err, results, run_id) if idle_ok else None
        if idle_ok and self.frame is not None and self.key is not None and getattr(self, '_idle_sig', None) == sig:
            self.frame['phase'] = copy.deepcopy(phase) if phase else None
            self.captured = time.monotonic()
            return self.frame
        data = {'running': running, 'phase': phase, 'chatError': chat_err,
                'results': results, 'run': run_id,
                'rejected': rejected, 'switched': switched,
                'receipts': self.receipts, 'protocol': 2, 'sendFIFO': 1, 'stopForInput': 1, 'inputCtl': 1,
                'replies': replies}
        if settled and hasattr(self, '_settled_blobs'):
            rc_blob, rp_blob = self._settled_blobs
            p1 = json.dumps({'chatError': chat_err, 'inputCtl': 1, 'phase': ph, 'protocol': 2}, sort_keys=True, ensure_ascii=False)
            p2 = json.dumps({'rejected': rejected}, ensure_ascii=False)
            p3 = json.dumps({'results': results, 'run': run_id, 'running': running, 'sendFIFO': 1,
                             'stopForInput': 1, 'switched': switched}, sort_keys=True, ensure_ascii=False)
            key = f'{p1[:-1]}, "receipts": {rc_blob}, {p2[1:-1]}, "replies": {rp_blob}, {p3[1:]}'
        else:
            key = json.dumps({**data, 'phase': ph}, sort_keys=True, ensure_ascii=False)
        if key != self.key or self.frame is None:
            if key != self.key:
                self.version += 1
                self.key = key
            self.frame = copy.deepcopy({'epoch': self.epoch, 'version': self.version, **data})
        else:
            self.frame['phase'] = copy.deepcopy(phase) if phase else None
        self._idle_sig = sig
        self.captured = time.monotonic()
        return self.frame

    def peek(self, tab):
        """推送去重用的快路：状态版本没变时不深拷贝整棵树；返回值仅作只读或序列化，要改嵌套字段调 read。"""
        with self.lock:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                if self.frame is not None:
                    frame = dict(self.frame)
                    if frame.get('phase'):
                        frame['phase'] = {**frame['phase'], 'age': round(frame['phase'].get('age', 0) + time.monotonic() - self.captured, 1)}
                    return frame
            return dict(self._sync(tab))

    def read(self, tab):
        with self.lock:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                if self.frame is not None:
                    frame = copy.deepcopy(self.frame)
                    if frame.get('phase'):
                        frame['phase']['age'] = round(frame['phase'].get('age', 0) + time.monotonic() - self.captured, 1)
                    return frame
            return copy.deepcopy(self._sync(tab))
