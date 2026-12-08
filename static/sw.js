// 后台完工通知的 service worker（js/notify.js 在「本机偏好」打开「后台完工通知」时注册，作用范围整站；服务器那边是 core/notify.py）。
// 只管两件事：收到推送（服务器加密发出、浏览器解好交来的 JSON：title、body、sid、kind、t）就弹系统通知；
// 点了通知把查看器切到前台、叫那一页打开那个会话，没有开着的页面就开一页，地址带 #s=<会话编号>（app.js 的 openShared 认它）。
// 不接管网页请求（没有 fetch 处理），页面加载照旧走网络，不缓存任何东西。
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));

self.addEventListener('push', e => {
  let d;
  try {
    d = e.data ? e.data.json() : {};
  } catch (err) {   // 不是 JSON：照原文弹，总比不弹好（Chrome 要求每条推送都弹通知）
    d = { body: e.data ? e.data.text() : '' };
    console.warn('后台完工通知：推送内容不是 JSON', err);
  }
  // 同一个会话用同一个 tag：新的顶掉旧的那条，renotify 让顶掉时照样响一下、弹横幅
  e.waitUntil(self.registration.showNotification(d.title || '会话做完了', {
    body: d.body || '', tag: d.sid ? `done-${d.sid}` : 'done', renotify: true, lang: 'zh-CN',
    icon: '/icons/icon-192.png', timestamp: d.t ? Math.round(d.t * 1000) : Date.now(), data: { sid: d.sid || '' },
  }));
});

self.addEventListener('notificationclick', e => {
  e.notification.close();
  const sid = e.notification.data?.sid || '';
  e.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const win = wins.find(c => c.focused) || wins.find(c => c.visibilityState === 'visible') || wins[0];
    if (win) {
      await win.focus();
      if (sid) win.postMessage({ cc: 'open', sid });   // js/notify.js 收到就打开它
      return;
    }
    await self.clients.openWindow(sid ? `/#s=${encodeURIComponent(sid)}` : '/');
  })());
});
