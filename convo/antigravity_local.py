"""本机 Antigravity 账号管理：和网页端共用同一套业务函数，由内核核对服务属主 UID。
不使用网页登录密码，不读取提供方令牌；可由服务属主在本机或经 ssh 运行 ccagy 调用。
"""
import asyncio
import contextlib
import json
import os
import socket
import stat
import struct
from core.instance import DATA
from convo import antigravity as ag

SERVER = None
PATH = DATA / 'antigravity' / 'admin.sock'

async def dispatch(req):
    command = req.get('command')
    aid = req.get('account')
    if isinstance(command,str) and command.startswith('viewer-'):
        # 复用现有属主套接字去调用原聊天函数；不索取网页密码或绕开会话归属检查。
        from convo import routes, acp_viewer
        from core.web import used_tab
        from ledger import users
        if not acp_viewer.INSTALLED:raise ValueError('主聊天适配尚未加载')
        owner=req.get('owner')
        if owner not in users.ADMINS:raise ValueError('本机代办必须明确指定已有查看器账号')
        me=users.Who(owner,True)
        if command=='viewer-health':
            from core import routes as core_routes, push, hostfs
            cfg=await asyncio.to_thread(core_routes.get_config,me)
            side=await asyncio.to_thread(core_routes.side_page,limit=3,me=me)
            page=json.loads(side.body)
            readable=False
            for row in page.get('items',[]):
                path=row.get('path','')
                if path and not path.startswith(str(acp_viewer.ROOT)):
                    target=await asyncio.to_thread(push.open_target,core_routes.NewTab(path=path,focus=False),me)
                    opened=await push.open_tab_async(target,False)
                    readable=bool(opened.session.items)
                    break
            return {'nativeAcp':cfg.get('nativeAcp'), 'accounts':len(cfg.get('accounts',[])),
                    'otherAccounts':sum(a.get('engine')!='acp' for a in cfg.get('accounts',[])),
                    'recentSessions':len(page.get('items',[])), 'existingSessionReadable':readable}
        if command=='viewer-new':
            body=routes.NewSession(**req.get('body',{}))
            if not acp_viewer.account_row(body.account):raise ValueError('本入口仅代办原生ACP会话')
            return await routes.new_session(body,me)
        if command=='viewer-birth':
            birth=routes.births.get(req.get('birth'))
            if not birth or birth.me.name!=owner:raise ValueError('找不到此账号刚建的会话')
            return birth.message()
        tab=used_tab(req.get('tab'),me)
        if not acp_viewer.is_tab(tab):raise ValueError('本入口仅代办原生ACP会话')
        if command=='viewer-get':
            await asyncio.to_thread(tab.session.poll)
            return {**tab.brief(),'items':tab.session.items}
        if command=='viewer-say':return await routes.say_in(tab.id,routes.Say(**req.get('body',{})),me)
        if command=='viewer-stop':return await routes.interrupt(tab.id,False,me)
        raise ValueError('不认识的主聊天代办命令')
    if command == 'default': return await ag.register_default(req.get('label', 'agy'))
    if command == 'session-new': return await ag.new_session(ag.NewBody(**req.get('body', {})))
    if command == 'session-get': return await ag.snapshot(req.get('session'))
    if command == 'session-connect': return await ag.reconnect(req.get('session'))
    if command == 'session-model': return await ag.select_model(req.get('session'), ag.ModelBody(**req.get('body', {})))
    if command == 'session-prompt': return await ag.prompt(req.get('session'), ag.PromptBody(**req.get('body', {})))
    if command == 'session-stop': return await ag.stop(req.get('session'))
    if command == 'session-disconnect': return await ag.disconnect(req.get('session'))
    if command == 'session-approve': return await ag.approve(req.get('session'), req.get('permission'), ag.ApprovalBody(**req.get('body', {})))
    if command == 'list': return await ag.overview()
    if command == 'add': return await ag.add_account(ag.AccountBody(label=req.get('label', '')))
    if command == 'login': return await ag.start_login(aid)
    if command == 'status': return await ag.login_status(aid)
    if command == 'code': return await ag.login_code(aid, ag.CodeBody(code=req.get('code', '')))
    if command in ('enable', 'disable'): return await ag.toggle_account(aid, ag.EnableBody(enabled=command == 'enable'))
    raise ValueError('不认识的命令')

async def serve(reader, writer):
    try:
        if not ag.enabled(): raise ValueError('此实例未启用原生Antigravity')
        raw = writer.get_extra_info('socket').getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('3i'))
        _, uid, _ = struct.unpack('3i', raw)
        if uid != os.getuid(): raise PermissionError('只接受查看器运行账号在本机发起的命令')
        line = await asyncio.wait_for(reader.readline(), 5)
        if len(line) > 16384: raise ValueError('请求太长')
        req = json.loads(line)
        if not isinstance(req, dict): raise ValueError('请求格式错误')
        result = await dispatch(req)
        answer = {'ok': True, 'result': result}
    except Exception as exc:
        answer = {'ok': False, 'error': str(getattr(exc, 'detail', exc))}
    try:
        writer.write((json.dumps(answer, ensure_ascii=False)+'\n').encode())
        await writer.drain()
    finally:
        writer.close()
        with contextlib.suppress(Exception): await writer.wait_closed()

async def start():
    global SERVER
    if not ag.enabled() or SERVER is not None: return
    await asyncio.to_thread(ag.mkdir, PATH.parent)
    if PATH.exists() or PATH.is_symlink():
        st = PATH.lstat()
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
            raise RuntimeError('本机管理套接字类型或属主不符，拒绝覆盖')
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            probe.settimeout(.2)
            probe.connect(str(PATH))
        except (ConnectionRefusedError, FileNotFoundError): PATH.unlink(missing_ok=True)
        else: raise RuntimeError('本机管理套接字已被使用，拒绝覆盖')
        finally: probe.close()
    SERVER = await asyncio.start_unix_server(serve, str(PATH), limit=16385)
    os.chmod(PATH, 0o600)

async def stop():
    global SERVER
    if SERVER:
        SERVER.close(); await SERVER.wait_closed(); SERVER = None
        PATH.unlink(missing_ok=True)
