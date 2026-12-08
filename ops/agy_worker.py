"""原生agy执行用户的小助手：复用hostfs的socketpair/文件描述符协议，只使用标准库。
不监听网络、不读取查看器数据；权限来自运行它的UID，注册表和账本仍留在查看器。"""
import array,contextlib,fcntl,hashlib,json,os,shutil,socket,sqlite3,struct,sys,time,uuid
from pathlib import Path

def mkdir(path):
    path=Path(path);path.mkdir(parents=True,exist_ok=True,mode=0o700)
    if path.is_symlink() or path.stat().st_uid!=os.getuid():raise RuntimeError('原生执行目录属主或类型不符')
    path.chmod(0o700);return path

def write_json(path,value):
    path=Path(path);mkdir(path.parent)
    if path.is_symlink():raise RuntimeError('不覆盖符号链接')
    tmp=path.parent/('.'+str(uuid.uuid4()))
    try:
        with os.fdopen(os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'w') as f:
            json.dump(value,f,ensure_ascii=False);f.flush();os.fsync(f.fileno())
        os.replace(tmp,path)
    finally:tmp.unlink(missing_ok=True)

def items(home,cid):
    if str(uuid.UUID(cid))!=cid:raise ValueError('无效原生会话编号')
    home=Path(home);out=[home/'conversations'/(cid+s) for s in ('.db','.db-wal','.db-shm')]+[home/'brain'/cid]
    if (home/'annotations').exists():out+=sorted((home/'annotations').glob('*'+cid+'*'))
    return [p for p in out if p.exists() or p.is_symlink()]

def signature(home,cid):
    home=Path(home);h=hashlib.sha256()
    for root in items(home,cid):
        if root.name.endswith('-shm') or (root.name.endswith('-wal') and root.is_file() and not root.is_symlink() and root.stat().st_size==0):continue
        for p in [root,*(sorted(root.rglob('*')) if root.is_dir() and not root.is_symlink() else [])]:
            if p.is_symlink() or not (p.is_file() or p.is_dir()):raise RuntimeError('会话数据含链接或特殊文件，未迁移：'+str(p))
            h.update(str(p.relative_to(home)).encode());h.update(b'\0')
            if p.is_file():
                with p.open('rb') as f:
                    for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
            h.update(b'\0')
    return h.hexdigest()

class NativeTransfer:
    """同身份和双UID共用同一份迁移实现；事务期间一直持有两边presence锁。"""
    def __init__(self,src,dst,cid,source,target,root,expected=None):
        self.src,self.dst,self.cid,self.expected=src,dst,cid,expected
        self.source,self.target=Path(source),Path(target)
        if self.source.resolve()==self.target.resolve():raise RuntimeError('两个号指向同一个原生目录，未迁移')
        self.folder=mkdir(mkdir(Path(root)/'transfers')/str(uuid.uuid4()))
        self.old,self.new=mkdir(self.folder/'old'),mkdir(self.folder/'new')
        self.locks,self.moved,self.installed=[],[],[];self.signature=None;self.committed=False
    def lock(self):
        for home in sorted((self.source,self.target)):
            parent=mkdir(home/'presence');fd=os.open(parent/(self.cid+'.lock'),os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
            try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            except OSError:
                os.close(fd);raise RuntimeError('原生会话仍在其他进程中打开，请关闭后再切换账号') from None
            self.locks.append(fd)
    def close(self):
        for fd in self.locks:os.close(fd)
        self.locks.clear()
    def prepare(self):
        try:
            self.lock()
            for home in (self.source,self.target):
                for name in ('conversations','brain','annotations'):
                    if (home/name).is_symlink():raise RuntimeError('会话数据目录是链接，未迁移')
            db=self.source/'conversations'/(self.cid+'.db')
            if not db.is_file():raise RuntimeError('源账号找不到原生会话数据库，未切换账号')
            self.signature=signature(self.source,self.cid);existing=items(self.target,self.cid)
            if existing and (not self.expected or signature(self.target,self.cid)!=self.expected):raise RuntimeError('目标账号已有同名会话，且不是上次离开时的副本；为保留两边历史，没有覆盖或切换')
            out=self.new/'conversations'/db.name;mkdir(out.parent);deadline=time.monotonic()+5
            def progress(*_):
                if time.monotonic()>deadline:raise RuntimeError('会话数据库忙，未切换账号')
            wal=Path(str(db)+'-wal');uri=db.as_uri()+'?mode=ro'+('&immutable=1' if not wal.exists() or wal.stat().st_size==0 else '')
            with contextlib.closing(sqlite3.connect(uri,uri=True,timeout=2)) as a,contextlib.closing(sqlite3.connect(out)) as b:
                a.backup(b,pages=256,progress=progress,sleep=.02)
                if b.execute('pragma quick_check').fetchone()[0]!='ok':raise RuntimeError('会话数据库完整性检查失败')
            out.chmod(0o600)
            for p in items(self.source,self.cid):
                if p.parent.name=='conversations':continue
                q=self.new/p.relative_to(self.source);mkdir(q.parent)
                shutil.copytree(p,q) if p.is_dir() else shutil.copy2(p,q)
            if signature(self.source,self.cid)!=self.signature:raise RuntimeError('准备期间源会话发生变化，未迁移')
            write_json(self.folder/'state.json',{'state':'prepared','source':self.src,'target':self.dst,'native_id':self.cid})
            for p in existing:
                q=self.old/p.relative_to(self.target);mkdir(q.parent);os.replace(p,q);self.moved.append((p,q))
            for p in items(self.new,self.cid):
                q=self.target/p.relative_to(self.new);mkdir(q.parent);os.replace(p,q);self.installed.append(q)
            return self.signature
        except BaseException:
            try:self.rollback()
            finally:self.close()
            raise
    def rollback(self):
        failed=mkdir(self.folder/'failed')
        for p in reversed(self.installed):
            if p.exists():
                q=failed/p.relative_to(self.target);mkdir(q.parent);os.replace(p,q)
        self.installed.clear()
        for p,q in reversed(self.moved):os.replace(q,p)
        self.moved.clear()
    def commit(self):
        write_json(self.folder/'state.json',{'state':'committed','source':self.src,'target':self.dst,'native_id':self.cid})
        self.committed=True;self.close()

# 字段编号取自官方CLI自带的protobuf描述，见原生用量采集说明；只读生成记录，不解析提示词或提供方认证。
def protobuf_fields(data):
    if not isinstance(data, bytes) or len(data)>16*1024*1024:raise ValueError('原生元数据类型或长度不合法')
    pos=0;out={}
    def varint():
        nonlocal pos
        value=0
        for shift in range(0,70,7):
            if pos>=len(data):raise ValueError('原生元数据被截断')
            b=data[pos];pos+=1;value|=(b&127)<<shift
            if not b&128:return value
        raise ValueError('原生元数据整数过长')
    while pos<len(data):
        tag=varint();field,wire=tag>>3,tag&7
        if not field:raise ValueError('原生元数据字段编号无效')
        if wire==0:value=varint()
        elif wire in (1,2,5):
            size=varint() if wire==2 else 8 if wire==1 else 4
            end=pos+size
            if end>len(data):raise ValueError('原生元数据字段被截断')
            value=data[pos:end];pos=end
        else:raise ValueError('原生元数据编码不支持')
        out.setdefault(field,[]).append(value)
    return out

def packed_indices(parts):
    out=[]
    for part in parts:
        if isinstance(part,int):out.append(part);continue
        value=shift=0
        for b in part:
            value|=(b&127)<<shift
            if b&128:
                shift+=7
                if shift>=70:raise ValueError('原生步骤编号过长')
            else:out.append(value);value=shift=0
        if shift:raise ValueError('原生步骤编号被截断')
    return out

def usage_metadata(raw):
    fields=protobuf_fields(raw)
    names={1:'model_enum',2:'input_tokens',3:'output_tokens',4:'cache_write_tokens',5:'cache_read_tokens',9:'thinking_tokens',10:'response_tokens'}
    out={}
    for n,name in names.items():
        values=fields.get(n,[])
        if len(values)>1 or any(not isinstance(v,int) for v in values):raise ValueError('原生用量字段类型或次数不符')
        out[name]=values[0] if values else 0
    return out

def generation_boundary(path):
    path=Path(path)
    if path.is_symlink() or not path.is_file():raise ValueError('原生会话数据库不存在或为链接')
    wal=Path(str(path)+'-wal');uri=path.as_uri()+'?mode=ro'+('&immutable=1' if not wal.exists() or not wal.stat().st_size else '')
    with contextlib.closing(sqlite3.connect(uri,uri=True,timeout=1)) as db:
        value=db.execute('SELECT max(idx) FROM gen_metadata').fetchone()[0]
    return -1 if value is None else value

def step_boundary(path):
    path=Path(path)
    if path.is_symlink() or not path.is_file():raise ValueError('原生会话数据库不存在或为链接')
    wal=Path(str(path)+'-wal');uri=path.as_uri()+'?mode=ro'+('&immutable=1' if not wal.exists() or not wal.stat().st_size else '')
    with contextlib.closing(sqlite3.connect(uri,uri=True,timeout=1)) as db:
        cols={r[1] for r in db.execute('PRAGMA table_info(steps)')}
        value=db.execute('SELECT max(idx) FROM steps').fetchone()[0] if 'idx' in cols else None
    return -1 if value is None else value

def protobuf_selected(blob, start, length, wanted, ranged=()):
    """只读取计费字段；大块请求/上下文按长度跳过，既不复制也不解码。"""
    end=start+length
    if start<0 or length<0 or end>len(blob):raise ValueError('原生元数据范围不合法')
    pos=start;out={}
    def varint():
        nonlocal pos
        value=0
        for shift in range(0,70,7):
            if pos>=end:raise ValueError('原生元数据被截断')
            blob.seek(pos);v=blob.read(1)
            if len(v)!=1:raise ValueError('原生元数据被截断')
            pos+=1;byte=v[0];value|=(byte&127)<<shift
            if not byte&128:return value
        raise ValueError('原生元数据整数过长')
    while pos<end:
        tag=varint();field,wire=tag>>3,tag&7
        if not field:raise ValueError('原生元数据字段编号无效')
        if wire==0:
            value=varint()
            if field in wanted:out.setdefault(field,[]).append(value)
            continue
        if wire not in (1,2,5):raise ValueError('原生元数据编码不支持')
        size=varint() if wire==2 else 8 if wire==1 else 4
        if size>end-pos:raise ValueError('原生元数据字段被截断')
        if field in wanted:
            if field in ranged:
                if wire!=2:raise ValueError('原生嵌套元数据编码不符')
                value=(pos,size)
            else:
                if size>16*1024*1024:raise ValueError('原生计费字段超过读取上限')
                blob.seek(pos);value=blob.read(size)
                if len(value)!=size:raise ValueError('原生元数据被截断')
            out.setdefault(field,[]).append(value)
        pos+=size
    return out


def generation_rows(path,after=-1):
    # 用SQLite只读BLOB按字段读取；正常长会话的请求内容可以远大于计费字段。
    path=Path(path)
    if path.is_symlink() or not path.is_file():raise ValueError('原生会话数据库不存在或为链接')
    if type(after) is not int or after < -1:raise ValueError('无效生成记录边界')
    wal=Path(str(path)+'-wal');uri=path.as_uri()+'?mode=ro'+('&immutable=1' if not wal.exists() or not wal.stat().st_size else '')
    out=[]
    with contextlib.closing(sqlite3.connect(uri,uri=True,timeout=1)) as db:
        db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
        for rid,idx,size in db.execute('SELECT rowid,idx,length(data) FROM gen_metadata WHERE idx>? ORDER BY idx',(after,)):
            with db.blobopen('gen_metadata','data',rid,readonly=True) as blob:
                gen=protobuf_selected(blob,0,size,{1,2},{1});parts=gen.get(1,[])
                if not parts:continue
                if len(parts)!=1:raise ValueError('同一生成记录含多个模型调用，需更新采集器')
                chat=protobuf_selected(blob,*parts[0],{4,17,19,21,22},{17});uses=chat.get(4,[])
                if not uses:continue
                if len(uses)!=1:raise ValueError('同一生成记录含多份用量，需更新采集器')
                retry=[]
                for span in chat.get(17,[]):
                    retry.extend(usage_metadata(u) for u in protobuf_selected(blob,*span,{2}).get(2,[]))
            def text(n):
                values=chat.get(n,[])
                if len(values)>1:raise ValueError('原生模型字段重复')
                return values[0].decode('utf-8') if values else ''
            steps=packed_indices(gen.get(2,[]))
            created=None
            if steps:
                first=db.execute('SELECT metadata FROM steps WHERE idx=?',(min(steps),)).fetchone()
                if first and first[0]:
                    sf=protobuf_fields(first[0]);stamps=sf.get(1,[])
                    if stamps:
                        stamp=protobuf_fields(stamps[0]);created=stamp.get(1,[0])[0]+stamp.get(2,[0])[0]/1e9
            out.append({'generation':idx,'steps':steps,'created':created,'model':text(19),'model_full':text(22),'model_label':text(21),
                        'usage':usage_metadata(uses[0]),'retries':retry})
    return out

def protobuf_path(data,*path):
    """按字段号一层层往下取第一个值（取不到是 None）：子会话第 0 步载荷里的父会话编号（child_rows）。"""
    for field in path:
        if not isinstance(data,bytes):return None
        values=protobuf_fields(data).get(field)
        if not values:return None
        data=values[0]
    return data


def checkpoint_rows(home,cid,after=-1):
    """会话库里 after 之后已完成的上下文压缩步骤（step_type=23, status=3）：agy 的 /compact 和自动压缩写 steps 表与完整日志、不进 gen_metadata。
    从 metadata 读时间与完整 usage_metadata，从 step_payload 与完整日志取压缩摘要，算出压缩前后 token 数供计费与压缩分界共用。"""
    home=Path(home)
    if str(uuid.UUID(cid))!=cid:raise ValueError('无效原生会话编号')
    if type(after) is not int or after<-1:raise ValueError('无效步骤边界')
    for sub in ('conversations','brain'):
        if (home/sub).is_symlink():raise ValueError('原生会话目录是链接')
    path=home/'conversations'/(cid+'.db')
    if path.is_symlink() or not path.is_file():raise ValueError('原生会话数据库不存在或为链接')
    wal=Path(str(path)+'-wal');uri=path.as_uri()+'?mode=ro'+('&immutable=1' if not wal.exists() or not wal.stat().st_size else '')
    with contextlib.closing(sqlite3.connect(uri,uri=True,timeout=1)) as db:
        db.execute('PRAGMA query_only=ON');db.execute('BEGIN')
        cols={r[1] for r in db.execute('PRAGMA table_info(steps)')}
        if not ({'idx','step_type','metadata','step_payload'}<=cols):raw_rows=[]
        elif 'status' in cols:raw_rows=db.execute('SELECT idx,status,metadata,step_payload FROM steps WHERE idx>? AND step_type=23 ORDER BY idx',(after,)).fetchall()
        else:raw_rows=[(i,None,m,p) for i,m,p in db.execute('SELECT idx,metadata,step_payload FROM steps WHERE idx>? AND step_type=23 ORDER BY idx',(after,)).fetchall()]
    if not raw_rows:return []
    log_by_step={}
    brain_dir=home/'brain'/cid
    if not brain_dir.is_symlink():
        for name in ('transcript_full.jsonl','transcript.jsonl'):
            lp=brain_dir/'.system_generated'/'logs'/name
            if lp.is_symlink() or not lp.is_file():continue
            with lp.open(encoding='utf-8',errors='replace') as f:
                for line in f:
                    try:e=json.loads(line)
                    except ValueError:continue
                    if isinstance(e,dict) and e.get('type')=='CHECKPOINT' and e.get('status')=='DONE' and isinstance(e.get('step_index'),int):
                        log_by_step[e['step_index']]=e.get('content') if isinstance(e.get('content'),str) else ''
            if log_by_step:break
    def stamp_of(parts):
        if not parts:return None
        sf=protobuf_fields(parts[0]);return sf.get(1,[0])[0]+sf.get(2,[0])[0]/1e9
    out=[]
    for idx,status,meta,payload in raw_rows:
        if status is None:status=protobuf_fields(payload or b'').get(4,[0])[0]
        if status!=3:continue
        mf=protobuf_fields(meta) if meta else {}
        uses=mf.get(9,[])
        if len(uses)>1:raise ValueError('同一压缩步骤含多份用量，需更新采集器')
        use=usage_metadata(uses[0]) if uses else {'model_enum':0,'input_tokens':0,'output_tokens':0,'cache_write_tokens':0,'cache_read_tokens':0,'thinking_tokens':0,'response_tokens':0}
        retry=[]
        for r in mf.get(28,[]):
            retry.extend(usage_metadata(u) for u in protobuf_fields(r).get(2,[]))
        raw_sum=protobuf_path(payload or b'',30,5)
        sum_text=raw_sum.decode('utf-8',errors='replace') if isinstance(raw_sum,bytes) else ''
        full_text=log_by_step.get(idx) or sum_text
        pre_tokens=use['input_tokens']+use['cache_write_tokens']+use['cache_read_tokens']
        resp=use['response_tokens'] or max(0,use['output_tokens']-use['thinking_tokens'])
        if full_text and sum_text:shell=max(0,len(full_text.encode('utf-8'))-len(sum_text.encode('utf-8')))
        elif full_text and not resp:shell=len(full_text.encode('utf-8'))
        else:shell=0
        post_tokens=resp+(shell+3)//4
        if (resp or full_text) and post_tokens<=0:post_tokens=1
        out.append({'step':idx,'created':stamp_of(mf.get(1)),'finished':stamp_of(mf.get(8)),'usage':use,'retries':retry,
                    'summary':full_text,'pre_tokens':pre_tokens,'post_tokens':post_tokens})
    return out


def child_rows(home):
    """号目录里 agy 自己派出的子代理会话。agy 的输出流只给主会话的步骤，子代理是另一个原生会话，
    用量只在子会话自己的库里，结算需另外清点。子会话第 0 步的类型是 101（父会话派下来的任务），载荷 114→4 里 2 是子会话自己、
    3 是父会话。只读每个库第 0 步的类型、这两个编号和生成记录的最大编号，不读正文、不读别的步骤。
    返回 [{cid, parent, last}]；第 0 步是 101 却认不出结构的给 {cid, error}，不猜。"""
    out=[]
    for path in sorted((Path(home)/'conversations').glob('*.db')):
        cid=path.name[:-3]
        try:
            if str(uuid.UUID(cid))!=cid or path.is_symlink() or not path.is_file():continue
        except ValueError:continue
        try:
            wal=Path(str(path)+'-wal');uri=path.as_uri()+'?mode=ro'+('&immutable=1' if not wal.exists() or not wal.stat().st_size else '')
            with contextlib.closing(sqlite3.connect(uri,uri=True,timeout=1)) as db:
                db.execute('PRAGMA query_only=ON')
                first=db.execute('SELECT step_type,step_payload FROM steps WHERE idx=0').fetchone()
                if not first or first[0]!=101:continue
                last=db.execute('SELECT max(idx) FROM gen_metadata').fetchone()[0]
            me,parent=(protobuf_path(first[1] or b'',114,4,n) for n in (2,3))
            if me!=cid.encode() or not parent or str(uuid.UUID(parent.decode()))!=parent.decode():
                raise ValueError('子会话第 0 步里认不出父会话编号')
        except (ValueError,OSError,sqlite3.Error) as e:
            out.append({'cid':cid,'error':f'{type(e).__name__}: {e}'[:300]});continue
        out.append({'cid':cid,'parent':parent.decode(),'last':-1 if last is None else last})
    return out

def request_text(content):
    """原生完整日志给用户消息套请求/时刻标签；只剥掉这一层外壳，不改正文任何字节。"""
    if not isinstance(content,str):return content
    start='<USER_REQUEST>\n'
    if content.startswith(start):
        body,sep,meta=content[len(start):].rpartition('\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n')
        if sep:
            _,end,extra=meta.partition('\n</ADDITIONAL_METADATA>')
            extra=extra.strip()
            if end and (not extra or (extra.startswith('<USER_SETTINGS_CHANGE>\n') and extra.endswith('\n</USER_SETTINGS_CHANGE>'))):return body
    return content


def import_receipt(home,cid,marker,sha256,ack):
    """核对唯一段标记和完整日志正文，绝不拿SQLite已入库等同模型已读到。"""
    home=Path(home)
    if str(uuid.UUID(cid))!=cid or not marker.startswith(('CCV-HISTORY-','CCV-MESSAGE-')):raise ValueError('导入标记不合法')
    lock=home/'presence'/(cid+'.lock')
    fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW)
    try:
        try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise RuntimeError('原生会话仍有进程使用，请等它停止后恢复') from None
        path=home/'conversations'/(cid+'.db')
        wal=Path(str(path)+'-wal');uri=path.as_uri()+'?mode=ro'+('&immutable=1' if not wal.exists() or not wal.stat().st_size else '')
        with contextlib.closing(sqlite3.connect(uri,uri=True,timeout=1)) as db:
            db.execute('PRAGMA query_only=ON')
            found=db.execute('SELECT idx FROM steps WHERE instr(step_payload,?)>0 ORDER BY idx',(marker.encode(),)).fetchall()
        if not found:return {'state':'absent'}
        log=home/'brain'/cid/'.system_generated/logs/transcript_full.jsonl'
        if not log.is_file():return {'state':'unknown'}
        # 日志可能包含同一轮的中间快照；按step_index取最后的已知状态。
        entries={}
        with log.open() as f:
            for line in f:
                e=json.loads(line)
                if isinstance(e,dict):entries[e['step_index']]=e
        selected=None
        for index,e in sorted(entries.items()):
            content=request_text(e.get('content'))
            if e.get('type')=='USER_INPUT' and isinstance(content,str) and marker in content and hashlib.sha256(content.encode()).hexdigest()==sha256:
                selected=index
        if selected is None:return {'state':'unknown'}
        for index,e in sorted(entries.items()):
            if index<=selected:continue
            if e.get('type')=='USER_INPUT':break
            if e.get('type')=='PLANNER_RESPONSE' and e.get('status')=='DONE' and not e.get('tool_calls'):
                if not ack or (e.get('content') or '').strip()==ack:return {'state':'confirmed','response':e.get('content') or ''}
        return {'state':'received'}
    finally:os.close(fd)


TRANSFERS={}
def handle(req):
    op=req['op'];p=Path(req['path']) if 'path' in req else None
    if op=='mkdir':mkdir(p)
    elif op=='json':write_json(p,req['value'])
    elif op=='open':
        modes={'a':os.O_WRONLY|os.O_APPEND|os.O_CREAT,'x':os.O_WRONLY|os.O_EXCL|os.O_CREAT,'w':os.O_WRONLY|os.O_TRUNC|os.O_CREAT,'r':os.O_RDONLY}
        return None,os.open(p,modes[req['mode']]|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
    elif op=='replace':os.replace(req['source'],req['target'])
    elif op=='chmod':
        if p.is_symlink() or p.stat().st_uid!=os.getuid() or req['mode'] & ~0o777:raise RuntimeError('不能修改此文件权限')
        p.chmod(req['mode'])
    elif op=='link':
        if p.is_symlink():
            if os.readlink(p)!=req['target']:raise RuntimeError('现有软链接目标不一致，未改动')
        elif p.exists():raise RuntimeError('目标已存在且不是软链接，未改动')
        else:os.symlink(req['target'],p)
    elif op=='trust':
        try:value=json.loads(p.read_text())
        except FileNotFoundError:value={}
        if not isinstance(value,dict):raise RuntimeError('账号设置不是JSON对象')
        real=os.path.realpath(req['cwd']);have=value.get('trustedWorkspaces') or []
        if real not in have:write_json(p,{**value,'trustedWorkspaces':[*have,real]})
    elif op=='generation-boundary':return generation_boundary(p),None
    elif op=='step-boundary':return step_boundary(p),None
    elif op=='generations':return generation_rows(p,req.get('after',-1)),None
    elif op=='signature':return signature(req['home'],req['cid']),None
    elif op=='transfer-new':
        t=NativeTransfer(**req['args']);key=str(uuid.uuid4());TRANSFERS[key]=t
        return {'key':key,'folder':str(t.folder)},None
    elif op.startswith('transfer-'):
        t=TRANSFERS[req['key']];action=op.removeprefix('transfer-')
        if action not in ('prepare','commit','rollback','close'):raise ValueError('未知迁移动作')
        result=getattr(t,action)()
        if action=='close':TRANSFERS.pop(req['key'],None)
        return result,None
    else:raise ValueError('未知原生文件操作')
    return None,None

def serve():
    # 传输复用hostfs._Client的长度帧和SCM_RIGHTS，不新增认证或网络入口。
    sock=socket.socket(fileno=0)
    def read(n):
        b=b''
        while len(b)<n:
            v=sock.recv(n-len(b))
            if not v:raise EOFError
            b+=v
        return b
    try:
        while True:
            n=struct.unpack('!I',read(4))[0]
            if n>32*1024*1024:raise ValueError('请求过大')
            req=json.loads(read(n));fd=None
            try:r,fd=handle(req);reply={'id':req['id'],'ok':True,'r':r,'fd':fd is not None}
            except Exception as e:reply={'id':req['id'],'ok':False,'errno':getattr(e,'errno',None) or 5,'msg':str(e),'file':getattr(e,'filename',None)}
            data=json.dumps(reply,ensure_ascii=False).encode();frame=struct.pack('!I',len(data))+data
            try:
                if fd is None:sock.sendall(frame)
                else:
                    sent=sock.sendmsg([frame],[(socket.SOL_SOCKET,socket.SCM_RIGHTS,array.array('i',[fd]))]);sock.sendall(frame[sent:])
            finally:
                if fd is not None:os.close(fd)
    except (EOFError,BrokenPipeError,ConnectionResetError):pass
    finally:
        for t in TRANSFERS.values():
            try:
                if not t.committed:t.rollback()
            finally:t.close()
        sock.close()

if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='generations':
        print(json.dumps(generation_rows(**json.loads(sys.argv[2]))))
    elif len(sys.argv)>1 and sys.argv[1]=='checkpoints':
        print(json.dumps(checkpoint_rows(**json.loads(sys.argv[2]))))
    elif len(sys.argv)>1 and sys.argv[1]=='children':
        print(json.dumps(child_rows(**json.loads(sys.argv[2]))))
    elif len(sys.argv)>1 and sys.argv[1]=='receipt':
        print(json.dumps(import_receipt(**json.loads(sys.argv[2]))))
    elif len(sys.argv)>1 and sys.argv[1]=='cgroup':
        # 双UID实例在sudo换身份前、还归查看器用户时先把进程写进按用户分盘的子组（同claude_as_user.sh），写不进去照常起。
        try:Path(sys.argv[2]).write_text(str(os.getpid()))
        except OSError:print('没能放进按用户分盘的组，照常启动',file=sys.stderr,flush=True)
        os.execvp(sys.argv[3],sys.argv[3:])
    elif len(sys.argv)>1 and sys.argv[1]=='exec':
        # 同身份实例在这里写进按用户分盘的组；在服务组里把继承自查看器的 -900 调回 0、nice 10（同 claude_via_bashrc.sh）。
        if iocg:=os.environ.pop('CC_VIEWER_IOCG',None):
            try:Path(iocg).write_text(str(os.getpid()))
            except OSError:print('没能放进按用户分盘的组，照常启动',file=sys.stderr,flush=True)
        try:cg=Path('/proc/self/cgroup').read_text()
        except OSError:cg=''
        if '/ccstack.slice/' in cg:
            try:Path('/proc/self/oom_score_adj').write_text('0')
            except OSError:print('没能调回 oom_score_adj，照常启动',file=sys.stderr,flush=True)
            with contextlib.suppress(OSError):
                if (cur:=os.nice(0))<10:os.nice(10-cur)
        # sudo已换成执行身份；工作目录也必须在换身份之后进入。
        os.chdir(sys.argv[2])
        if os.getpgrp()!=os.getpid():os.setpgid(0,0)
        if sys.argv[3]=='announce':print(json.dumps({'agy_viewer_pid':os.getpid()}),flush=True)
        os.execvpe(sys.argv[4],sys.argv[4:],os.environ)
    else:serve()
