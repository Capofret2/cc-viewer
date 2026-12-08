// 讯飞语音输入：登录了的人输入框发送按钮左边多一个波形按钮，用设置里自己配的讯飞服务和密钥，没配就用查看器账号配的那份（服务器 voice.py，跟着账号存）。
// 点一下开始说，识别出的字边说边写进输入框（光标处），再点一下结束；也可以按住说、松开结束（voiceDown / voiceUp）。不自动发送。
// 浏览器直接连讯飞：每次开口先问服务器要一个签好的地址（/api/voice/sign，密钥不出服务器），
// 麦克风经 voice-worklet.js 降到 16kHz、每 40ms 一帧发过去。协议照一套已在用的讯飞语音输入脚本：
// v1（中英识别大模型）和 v2（听写、中文识别大模型）两种帧格式；dwa=wpgs 时讯飞会回头改前面的字（rpl 带 rg 指明换掉哪几段），按 sn 记各段。
// 讯飞一次连接最多 60 秒，说到 55 秒先接上一条新连接、再让旧的收尾，旧的最后几个字照样收得到，接缝处不丢音频（没连上时攒着）。
// 停下不说满 eos（10 秒）讯飞也会自己收尾、结束这条连接：没点结束就马上接一条新的接着听，最近 2 秒的音频补发给新连接，
// 讯飞判定收尾到页面收到这段时间里开口说的字不丢（以前不接，麦克风开着、界面照旧聆听中，后面说的全发进关掉的连接）。
// 浏览器只在 https（或本机地址）的页面上给麦克风，局域网的 http 地址用不了，点了照实说
// 设置里也能改用 DeepSeek 的语音识别（第二项，服务器 voice.py 的 recognize）：它不支持流式，开口时服务器回 proto deepseek，
// 这里不连讯飞，只把 16kHz 的音频攒下来，说完拼成 wav 整段交给 /api/voice/asr，识别出的字一次写进输入框；一段最长 maxSec（120 秒），说满自动结束
const { reactive } = Vue;
import { api, say, fail, buzz } from './util.js';

const SEGMENT_MS = 55_000;     // 一条连接用到这么久就接新的
const REPLAY_N = 50;           // 讯飞静音收尾后补发给新连接的最近几帧（每帧 40ms，共 2 秒）；这之前已经静了 10 秒，补发不会重复认字
const MAX_MS = 10 * 60_000;    // 一次最长说这么久（防忘了关，一直耗讯飞的额度）
const FINAL_WAIT_MS = 5_000;   // 点了结束以后最多等讯飞这么久给最后的字
const HOLD_MS = 400;           // 按住这么久再松开算「按住说话」，松开就结束；短于它算点了一下
const WAVE_N = 14;             // 状态卡片的波形半边几根竖条（正中一根，两边对称，一共 2N-1 根）
const TALK_LV = 0.12;          // 音量（和语音键竖条同一刻度，0～1）过这么多算在说话，波形顶替「聆听中」
const TALK_HOLD_MS = 1000;     // 停下不说这么久，波形淡出、字淡回来

const b64 = buf => {
  const u = new Uint8Array(buf);
  let s = '';
  for (let i = 0; i < u.length; i += 0x8000) s += String.fromCharCode.apply(null, u.subarray(i, i + 0x8000));
  return btoa(s);
};
const unb64 = s => new TextDecoder().decode(Uint8Array.from(atob(s), c => c.charCodeAt(0)));

// 攒下的 16 位 PCM 帧拼成 wav（单声道 16kHz），DeepSeek 认 16 位 PCM WAV
function toWav(frames) {
  const n = frames.reduce((s, f) => s + f.byteLength, 0);
  const buf = new ArrayBuffer(44 + n), v = new DataView(buf);
  const str = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
  str(0, 'RIFF'); v.setUint32(4, 36 + n, true); str(8, 'WAVE'); str(12, 'fmt ');
  v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, 16000, true); v.setUint32(28, 32000, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true);
  str(36, 'data'); v.setUint32(40, n, true);
  let o = 44;
  for (const f of frames) { new Uint8Array(buf, o, f.byteLength).set(new Uint8Array(f)); o += f.byteLength; }
  return new Blob([buf], { type: 'audio/wav' });
}

async function recognize(wav) {
  let res;
  try {
    res = await fetch('/api/voice/asr', { method: 'POST', body: wav, headers: { 'Content-Type': 'audio/wav' } });
  } catch { throw new Error('无法连接服务器'); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `${res.status} ${res.statusText}`);
  return data;
}

export function useVoice({ current, composerInput, autoGrow, globalSettings }) {
  // 正在说的那一次：tab 是开口时的标签页（中途切走了字照样写回它），state 是 connecting（取地址、开麦克风）/ live / closing（等最后的字）
  // talking：这会儿在说话（音量过 TALK_LV、停下不到 TALK_HOLD_MS），状态卡片上的「聆听中」换成波形
  // provider：xfyun / deepseek，状态卡片照它写字（DeepSeek 没有连接要建，收尾是在整段识别）
  const rec = reactive({ tab: null, state: '', talking: false, provider: '' });
  let run = null;   // 这一次的内部状态，不放进响应式（每 40ms 改一回，不必让整页重画）

  // 波形按钮跟着音量动：直接改按钮上的 --lv，不经 Vue（吃什么发帖框里那颗也是，eat.js）
  const setLevel = lv => {
    for (const b of document.querySelectorAll('.composer .voice.on, .eat-mic.on')) b.style.setProperty('--lv', Math.min(1, lv * 6).toFixed(2));
  };

  // 输入框里的字 = 开口时光标前的 + 各条连接认出的 + 光标后的
  // 说着说着输入框被别的改了（点了发送清空、自己动手改了字）：以改后的内容为准接着往后写，已经写进去的那些字不再管
  function render() {
    if (!run) return;
    const text = run.sessions.map(s => s.text).join('');
    if (run.shown != null && run.tab.draft !== run.shown) {
      Object.assign(run, { before: run.tab.draft, after: '', skip: run.written });
    }
    run.written = text.length;
    run.tab.draft = run.shown = run.before + text.slice(run.skip) + run.after;
    if (current.value === run.tab) autoGrow();
  }

  async function sign() {
    return api('/api/voice/sign', { method: 'POST' });
  }

  // 一条讯飞连接：音频先攒在 queue 里，连上了一起发；收到 status 2（最后的结果）或出错、断开都算完（done）。
  // sentEnd：已经交过结尾帧（status 2），之后不再往里发
  function openSession(signed) {
    const s = { ws: null, open: false, first: true, seq: 0, queue: [], segs: {}, text: '', ended: false, finished: false, sentEnd: false };
    s.done = new Promise(res => (s.finish = () => { if (!s.finished) { s.finished = true; res(); } }));
    s.ws = new WebSocket(signed.url);
    s.ws.onopen = () => {
      s.open = true;
      if (run?.sessions[0] === s) buzz('live');   // 这一次头一条连接连上了，可以说了；55 秒续接的不振
      for (const f of s.queue.splice(0)) sendFrame(s, signed, f.pcm, f.status);
    };
    s.ws.onmessage = e => onMessage(s, signed, e.data);
    s.ws.onerror = () => {};   // 具体原因在 onclose 里说
    s.ws.onclose = e => {
      if (!s.finished && run && !s.ended) stopWith(`讯飞连接断开了（${e.code}${e.reason ? `：${e.reason}` : ''}）`);
      s.finish();
    };
    return s;
  }
  function push(s, signed, pcm, status = 1) {
    if (s.ended || s.sentEnd) return;   // 已经结束的连接发了也是白发
    if (status === 2) s.sentEnd = true;
    if (s.open) sendFrame(s, signed, pcm, status);
    else s.queue.push({ pcm, status });
  }
  function sendFrame(s, signed, pcm, status) {
    const audio = pcm ? b64(pcm) : '';
    const st = s.first ? 0 : status;
    let frame;
    if (signed.proto === 'v1') {
      s.seq += 1;
      frame = { header: { app_id: signed.appid, status: st },
                payload: { audio: { encoding: 'raw', sample_rate: 16000, channels: 1, bit_depth: 16, seq: s.seq, status: st, audio } } };
      if (s.first) frame.parameter = { iat: { domain: 'slm', language: 'zh_cn', accent: 'mandarin', eos: 10000, dwa: 'wpgs',
                                              result: { encoding: 'utf8', compress: 'raw', format: 'json' } } };
    } else {
      frame = { data: { status: st, format: 'audio/L16;rate=16000', encoding: 'raw', audio } };
      if (s.first) {
        frame.common = { app_id: signed.appid };
        frame.business = { language: 'zh_cn', domain: 'iat', accent: 'mandarin', vad_eos: 10000, dwa: 'wpgs',
                           ...(signed.resId ? { res_id: signed.resId } : {}) };
      }
    }
    // 还没发过音频就要结束（刚开口就点了结束）：先发一帧空的开头，再发结尾
    if (s.first && status === 2) { s.first = false; s.ws.send(JSON.stringify(frame)); return sendFrame(s, signed, null, 2); }
    s.first = false;
    try { s.ws.send(JSON.stringify(frame)); } catch { /* 断了由 onclose 报 */ }
  }
  function onMessage(s, signed, raw) {
    let d;
    try { d = JSON.parse(raw); } catch { return; }
    let code, msg, status, result;
    if (signed.proto === 'v1') {
      code = d.header?.code; msg = d.header?.message; status = d.header?.status;
      const t = d.payload?.result?.text;
      if (t) { try { result = JSON.parse(unb64(t)); } catch { /* 坏的一条不管 */ } }
    } else {
      code = d.code; msg = d.message; status = d.data?.status; result = d.data?.result;
    }
    if (code !== 0) {
      s.ended = true;
      stopWith(`讯飞返回错误 ${code}：${msg || '未知原因'}`);
      return s.finish();
    }
    if (result) {
      const word = (result.ws || []).map(w => w.cw?.[0]?.w || '').join('');
      if (result.pgs) {
        if (result.pgs === 'rpl' && result.rg) for (let i = result.rg[0]; i <= result.rg[1]; i++) delete s.segs[i];
        s.segs[result.sn] = word;
        s.text = Object.keys(s.segs).map(Number).sort((a, b) => a - b).map(k => s.segs[k]).join('');
      } else s.text += word;
      render();
    }
    if (status === 2) {
      s.ended = true; try { s.ws.close(); } catch {} s.finish();
      // 没交过结尾帧就收到最后结果：讯飞静音满 eos 自己收的尾。还在听、这是最新那条、没在续接，就接一条新的
      if (!s.sentEnd && run && rec.state === 'live' && last() === s && !run.pending) roll(run, run.recent.slice());
    }
  }

  // 换一条新连接接着听：frames 是要先补发给新连接的音频；新地址签回来之前来的音频都攒进 run.pending，连上了按顺序发。
  // 旧连接还没收尾的（55 秒到了）交一帧结尾，让它把最后的字送回来
  function roll(mine, frames) {
    const old = last();
    mine.segStart = Date.now();
    mine.pending = frames;
    sign().then(signed => {
      if (run !== mine) return;
      push(old, mine.signed, null, 2);
      mine.signed = signed;
      mine.sessions.push(openSession(signed));
      for (const p of mine.pending.splice(0)) push(last(), signed, p);
      mine.pending = null;
    }).catch(e => run === mine && stopWith(`续接讯飞连接失败：${e.message || e}`));
  }

  async function startVoice(tab) {
    if (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia) {
      return fail('语音输入', new Error('浏览器只在 https 地址上允许使用麦克风，请改用 https 地址打开'));
    }
    // 手机上 AudioContext 要在点按的那一下里建，等过别的再建会是暂停的
    const ctx = new AudioContext();
    const el = composerInput.value;
    const at = el && current.value === tab ? el.selectionEnd : tab.draft.length;
    run = { tab, ctx, stream: null, node: null, sessions: [], signed: null, started: 0, segStart: 0, pending: null, recent: [], shown: null, written: 0, skip: 0,
            before: tab.draft.slice(0, at), after: tab.draft.slice(at), ds: null };
    Object.assign(rec, { tab, state: 'connecting', talking: false, provider: globalSettings.voice?.use === 'deepseek' ? 'deepseek' : 'xfyun' });
    run.hist = []; run.talkAt = 0;
    const mine = run;
    try {
      const [stream, signed] = await Promise.all([
        navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } }),
        sign()]);
      if (run !== mine) { stream.getTracks().forEach(t => t.stop()); return; }   // 等的时候已经点了结束
      run.stream = stream;
      if (ctx.sampleRate < 16000) throw new Error(`麦克风采样率只有 ${ctx.sampleRate}Hz，低于讯飞要求的 16kHz`);
      await ctx.audioWorklet.addModule(new URL('./voice-worklet.js', import.meta.url));
      await ctx.resume();
      if (run !== mine) return;
      run.signed = signed;
      // DeepSeek：不连讯飞，音频攒在 ds.frames 里，说完整段交上去
      if (signed.proto === 'deepseek') Object.assign(run, { ds: { frames: [], maxMs: (signed.maxSec || 120) * 1000 } }), rec.provider = 'deepseek';
      else run.sessions.push(openSession(signed)), rec.provider = 'xfyun';
      run.started = run.segStart = Date.now();
      const node = run.node = new AudioWorkletNode(ctx, 'pcm16k');
      node.port.onmessage = e => onFrame(mine, e.data);
      ctx.createMediaStreamSource(stream).connect(node);
      rec.state = 'live';
    } catch (e) {
      const why = e?.name === 'NotAllowedError' ? '没有麦克风权限（浏览器或系统拒绝了）'
        : e?.name === 'NotFoundError' ? '没有找到麦克风' : e?.message || String(e);
      stopWith(why);
    }
  }

  function onFrame(mine, { pcm, level }) {
    if (run !== mine || rec.state !== 'live') return;
    setLevel(level);
    drawWave(level);
    const now = Date.now();
    if (run.ds) {
      run.ds.frames.push(pcm);
      if (now - run.started >= run.ds.maxMs) stopVoice(`已说满 ${run.ds.maxMs / 60000} 分钟（DeepSeek 一次最多识别这么长），自动结束`);
      return;
    }
    run.recent.push(pcm);
    if (run.recent.length > REPLAY_N) run.recent.shift();
    if (now - run.started > MAX_MS) {
      if (run.pending) run.pending.push(pcm);   // 正在续接：和平时一样攒着，连上了再发
      else push(last(), run.signed, pcm);
      return stopVoice('已说满 10 分钟，自动结束');
    }
    // 先接上新连接，再让旧的收尾：这一帧起的音频都进新连接，旧连接把最后的字送回来就关
    if (now - run.segStart > SEGMENT_MS && !run.pending) return roll(mine, [pcm]);
    if (run.pending) return void run.pending.push(pcm);   // 新地址还没签回来，攒着
    push(last(), run.signed, pcm);
  }
  const last = () => run.sessions[run.sessions.length - 1];

  // 状态卡片里的波形（index.html 的 vc-wave）：左右对称的一排竖条，整排一起跟着此刻的音量鼓起来、落下去，
  // 正中最高、越往两头越矮（包络），每根再带一点各自的起伏，看着是活的。不是把说过的音量往两边推（那样像在放录音）。
  // 每根的高度朝目标值走一半（涨得快、落得慢一点），不一帧一跳。
  // 音量和语音键上那五根竖条同一个刻度（×6 封顶 1）；直接画 canvas，不经 Vue（每 40ms 一回）。
  // 说话与否只在变了的时候改 rec.talking，模板据此在「聆听中」和波形之间淡入淡出
  function drawWave(lv) {
    const v = Math.min(1, lv * 6), now = Date.now();
    if (v > TALK_LV) run.talkAt = now;
    const talk = now - run.talkAt < TALK_HOLD_MS;
    if (rec.talking !== talk) rec.talking = talk;
    const s = Math.sqrt(v);   // 开根号：小声时也看得出起伏，大声时不一下子顶满
    for (let i = 0; i < WAVE_N; i++) {
      const env = 0.15 + 0.85 * Math.cos((i / WAVE_N) * Math.PI / 2) ** 1.5;
      const want = s * env * (0.7 + 0.3 * Math.random());
      const was = run.hist[i] || 0;
      run.hist[i] = was + (want - was) * (want > was ? 0.6 : 0.35);
    }
    const c = document.querySelector('.composer .voice-card .vc-wave');
    if (!c?.clientWidth) return;
    const dpr = devicePixelRatio || 1, w = c.clientWidth, h = c.clientHeight;
    if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) {
      c.width = Math.round(w * dpr); c.height = Math.round(h * dpr);
    }
    const g = c.getContext('2d');
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, w, h);
    g.fillStyle = getComputedStyle(c).color;
    const bw = 3, step = 6, mid = w / 2;
    for (let i = 0; i < WAVE_N; i++) {
      const bh = Math.max(bw, run.hist[i] * h);
      for (const x of i ? [mid - i * step, mid + i * step] : [mid]) {
        g.beginPath();
        g.roundRect(x - bw / 2, (h - bh) / 2, bw, bh, bw / 2);
        g.fill();
      }
    }
  }

  // 点了结束：停麦克风，把尾巴发出去，告诉讯飞说完了，等最后的字（最多 FINAL_WAIT_MS）
  async function stopVoice(note) {
    const mine = run;
    if (!mine || rec.state === 'closing') return;
    if (rec.state === 'connecting') return stopWith('');
    rec.state = 'closing';
    // 先让处理器把不满一帧的尾巴交出来，等它到了再停
    await new Promise(res => {
      const t = setTimeout(res, 300);
      mine.node.port.onmessage = e => {
        clearTimeout(t);
        if (mine.ds) mine.ds.frames.push(e.data.pcm);
        else if (mine.pending) mine.pending.push(e.data.pcm);
        else push(last(), mine.signed, e.data.pcm);
        res();
      };
      mine.node.port.postMessage('flush');
    });
    release(mine);
    if (mine.ds) return finishDeepSeek(mine, note);
    if (mine.pending) {
      // 正赶上续接、新地址还没回来：等它一会儿
      const until = Date.now() + 3000;
      while (mine.pending && Date.now() < until) await new Promise(r => setTimeout(r, 50));
    }
    if (run !== mine) return;
    push(last(), mine.signed, null, 2);
    const all = Promise.all(mine.sessions.map(s => s.done));
    const timeout = new Promise(res => setTimeout(() => res('timeout'), FINAL_WAIT_MS));
    const r = await Promise.race([all, timeout]);
    if (run !== mine) return;
    for (const s of mine.sessions) { s.ended = true; try { s.ws.close(); } catch {} }
    render();
    run = null;
    Object.assign(rec, { tab: null, state: '', talking: false });
    buzz('end');   // 状态卡片收起
    if (r === 'timeout') fail('语音输入', new Error('讯飞没有及时返回最后的结果，已保留目前识别出的文字'));
    else if (note) say(note);
  }
  // DeepSeek：麦克风已经停了，整段拼成 wav 交上去识别（状态卡片写「正在识别」），字一次写进开口时光标所在处。
  // 识别失败字不进输入框，照实报原因（余额不够、平台报错都在这里说）
  async function finishDeepSeek(mine, note) {
    let err = null, got = null;
    try {
      got = await recognize(toWav(mine.ds.frames));
    } catch (e) { err = e; }
    if (run !== mine) return;
    if (got) {
      mine.sessions = [{ text: got.text || '' }];
      render();
    }
    run = null;
    Object.assign(rec, { tab: null, state: '', talking: false });   // provider 留着：卡片缩回去的那一下字不变
    buzz('end');
    if (err) fail('语音识别', err);
    else if (!got.text) say('没有识别出文字');
    else if (note) say(note);
  }

  // 出错或者还没开始说就结束：停掉一切，已经认出来的字留在输入框里
  function stopWith(why) {
    const mine = run;
    if (!mine) return;
    release(mine);
    for (const s of mine.sessions) { s.ended = true; try { s.ws.close(); } catch {} }
    run = null;
    Object.assign(rec, { tab: null, state: '', talking: false });
    buzz('end');
    if (why) fail('语音输入', new Error(why));
  }
  function release(mine) {
    try { mine.node?.disconnect(); } catch {}
    mine.stream?.getTracks().forEach(t => t.stop());
    mine.ctx.close().catch(() => {});
    setLevel(0);
  }

  function toggleVoice(tab) {
    if (rec.tab) return rec.tab === tab ? stopVoice('') : fail('语音输入', new Error('另一个标签页正在语音输入，请先在那里结束'));
    startVoice(tab);
  }
  const voiceOn = tab => rec.tab === tab;

  // 按钮两种用法：点一下开始、再点一下结束；按住说、松开结束。
  // 按下就开口（不等松开，按住时说的头几个字不丢），松开时看按了多久：不到 HOLD_MS 算点了一下，接着说；
  // 按满了算按住说话，松开就结束。正在说的时候按下去，松开时结束（不管按多久）。
  // 指针抓在按钮上，手指滑出按钮再松开也收得到；被浏览器收走（pointercancel）也当松开，不然停不下来
  let press = null;
  function voiceDown(tab, e) {
    if (e.button !== 0) return;
    buzz('press');   // 按下就振（整页统一挂的点按钮那一下跳过语音键，见 app.js）
    try { e.currentTarget.setPointerCapture(e.pointerId); } catch {}
    press = { tab, at: Date.now(), fresh: !rec.tab };
    if (press.fresh) startVoice(tab);
  }
  function voiceUp(tab) {
    const p = press;
    press = null;
    if (!p || p.tab !== tab) return;
    // 触屏上按下那一下不算用户手势，万一 AudioContext 因此建出来是暂停的，松开这一下（算手势）再叫醒它
    run?.ctx.resume().catch(() => {});
    if (!p.fresh) return toggleVoice(tab);
    if (Date.now() - p.at >= HOLD_MS && rec.tab === tab) stopVoice('');
  }
  // 指针按下、松开已经处理过了，click 只管键盘（回车、空格按出来的 click 没有 detail）
  function voiceKey(tab, e) {
    if (e.detail === 0) toggleVoice(tab);
  }

  // 设置里「语音输入」那一项：服务器给了 voice 才有（{} 是没配，{shared} 是自己没配、用查看器账号那份），
  // 表单展开时填上自己已存的服务和 APPID，两个密钥留空是沿用；用别人那份时表单是空的，填了就改用自己的
  const voiceForm = reactive({ open: false, service: 5, appid: '', apiKey: '', apiSecret: '', busy: false });
  function openVoiceForm() {
    const v = globalSettings.voice || {};
    Object.assign(voiceForm, { open: !voiceForm.open, service: v.service || 5, appid: v.appid || '', apiKey: '', apiSecret: '' });
  }
  async function saveVoice() {
    if (voiceForm.busy) return;
    voiceForm.busy = true;
    try {
      globalSettings.voice = (await api('/api/voice', { method: 'PUT', body: {
        service: voiceForm.service, appid: voiceForm.appid, apiKey: voiceForm.apiKey, apiSecret: voiceForm.apiSecret } })).voice;
      voiceForm.open = false;
    } catch (e) {
      fail('保存语音输入配置', e);
    }
    voiceForm.busy = false;
  }
  // 设置里语音输入那一行的下拉：讯飞（第一项）还是 DeepSeek（服务器给了 voice.deepseek 才有）；选了马上存，没存上下拉弹回去
  const voiceUse = reactive({ busy: false });
  async function setVoiceUse(use) {
    if (voiceUse.busy || use === (globalSettings.voice?.use || 'xfyun')) return;
    voiceUse.busy = true;
    try {
      globalSettings.voice = (await api('/api/voice/use', { method: 'PUT', body: { use } })).voice;
      if (use === 'deepseek') voiceForm.open = false;
    } catch (e) {
      fail('切换语音识别服务', e);
    }
    voiceUse.busy = false;
  }
  async function clearVoice() {
    if (voiceForm.busy) return;
    voiceForm.busy = true;
    try {
      globalSettings.voice = (await api('/api/voice', { method: 'DELETE' })).voice;
      voiceForm.open = false;
    } catch (e) {
      fail('清除语音输入配置', e);
    }
    voiceForm.busy = false;
  }

  // DeepSeek 那一项下面只写此刻的单价，打折的写上原价和截止时刻（服务器按 voice_rates.json 给，过了截止自动按原价）。
  // 用哪个号、怎么计费、整段识别这些是内部做法，不写到界面上
  function dsPriceNote() {
    const d = globalSettings.voice?.deepseek;
    if (!d) return '';
    const until = d.until ? `，${new Date(d.until * 1000).toLocaleString('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' })} 截止` : '';
    return d.yuan < d.list ? `${d.yuan} 元/小时（${d.label || '优惠'}${until}，原价 ${d.list} 元/小时）` : `${d.list} 元/小时`;
  }

  return { voiceRec: rec, toggleVoice, voiceDown, voiceUp, voiceKey, voiceOn, voiceForm, openVoiceForm, saveVoice, clearVoice,
           voiceUse, setVoiceUse, dsPriceNote };
}
