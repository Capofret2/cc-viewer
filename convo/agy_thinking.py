"""反重力完整日志的只读尾读器：每轮单独一份，不把日志里的历史回复当成本轮。

文件由调用方固定到账号和原生会话；open_file 使用 antigravity.native_open 的同身份/双身份通道。
"""
import json
import os


class ThinkingLog:
    CHUNK = 1024 * 1024
    MAX_LINE = 64 * 1024 * 1024

    def __init__(self, path, open_file):
        self.path, self.open_file = path, open_file
        self.offset = 0
        self.identity = None
        self.anchor = b''
        self.buf = b''
        self.missing = True
        self.more = False
        self.rows = {}
        self.error = ''
        self.discard_line = False

    def _anchor(self, f):
        f.seek(max(0, self.offset - 128))
        self.anchor = f.read(min(128, self.offset))

    def baseline(self):
        """发送前跳过已有记录；文件稍后才建出来时从头读。"""
        try:
            with self.open_file(self.path, 'r') as text:
                f = text.buffer
                st = os.fstat(f.fileno())
                self.identity = (st.st_dev, st.st_ino)
                self.offset = st.st_size
                self._anchor(f)
                self.missing = False
        except FileNotFoundError:
            pass

    def poll(self, allowed):
        """每次最多读一块，半行留着；快照重写/换文件时重读，只接受本轮流里已出现的回复步号。"""
        try:
            with self.open_file(self.path, 'r') as text:
                f = text.buffer
                st = os.fstat(f.fileno())
                identity = (st.st_dev, st.st_ino)
                f.seek(max(0, self.offset - len(self.anchor)))
                changed = (identity != self.identity or st.st_size < self.offset
                           or f.read(len(self.anchor)) != self.anchor)
                if changed:
                    self.offset = 0
                    self.buf = b''
                    self.discard_line = False
                self.identity = identity
                f.seek(self.offset)
                chunk = f.read(self.CHUNK)
                self.offset += len(chunk)
                self._anchor(f)
                self.more = st.st_size > self.offset
                self.missing = False
        except FileNotFoundError:
            self.missing = True
            self.more = False
            return
        if self.discard_line:
            end = chunk.find(b'\n')
            if end < 0: return
            chunk = chunk[end + 1:]
            self.discard_line = False
        lines = (self.buf + chunk).split(b'\n')
        self.buf = lines.pop()
        if len(self.buf) > self.MAX_LINE:
            self.error = '思考日志有一行过长，未能读取该条思考'
            self.buf = b''
            self.discard_line = True
        for line in lines:
            if not line.strip():
                continue
            if len(line) > self.MAX_LINE:
                self.error = '思考日志有一行过长，未能读取该条思考'
                continue
            try:
                row = json.loads(line)
            except ValueError:
                self.error = '思考日志有记录无法解析'
                continue
            if not isinstance(row, dict):
                self.error = '思考日志的记录格式不正确'
                continue
            step = row.get('step_index')
            if row.get('type') != 'PLANNER_RESPONSE' or type(step) is not int:
                continue
            # 日志可能早于 stdout 写好；只留下当前边界以后的记录，稍后由流里的步号确认归属。
            if step < allowed:
                continue
            thought = row.get('thinking')
            if thought is not None and not isinstance(thought, str):
                self.error = '思考日志的文字字段格式不正确'
                continue
            self.rows[step] = thought or ''
