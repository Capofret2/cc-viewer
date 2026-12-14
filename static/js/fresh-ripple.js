// 新会话页的符号波纹：开着二次元风格界面时，从中间那朵云的圆心发出一道波，走过的地方亮起斜着排的三角、圈、叉、方块，走完留下一层镂空的痕迹。
// 云的动画不归这里管：每一帧量那三朵云此刻的位置、大小和透明度，符号的颜色按所在位置的云浓度算，只比那里的云深一点，云还没铺开、到了云边上就跟着淡掉。
// 云是页面元素，镂不掉，「镂空」是用页面底色盖在云上：云本身叠在底色上，盖一层底色和把云挖掉看着一样。
const { ref, onMounted, onUnmounted } = Vue;

const DELAY = 0.25, T = 1.8;   // 跟中间那朵云同时开始、同样长（style.css 的 cloud-puff）
const STEP = 8, DEEPER = 1.45;
const PEAK = { light: [0.15, 0.12, 0.12], dark: [0.26, 0.2, 0.2] };   // 三朵云最浓处相当于多少主题色（style.css 的 --c）
const ANG = -Math.PI / 6, CO = Math.cos(ANG), SI = Math.sin(ANG);
const LEVELS = 16;   // 透明度分档，一档一次描完：一屏上万个符号，一个个改透明度手机上跑不动
const smooth = v => { v = Math.min(1, Math.max(0, v)); return v * v * (3 - 2 * v); };
// 同云的 cubic-bezier(0.2, 0, 0, 1)
function ease(p) {
  p = Math.min(1, Math.max(0, p));
  let u = p;
  for (let i = 0; i < 6; i++) {
    const X = 0.6 * (1 - u) * (1 - u) * u + u * u * u, D = 0.6 * (1 - u) * (1 - u) - 1.2 * (1 - u) * u + 3 * u * u;
    if (Math.abs(D) < 1e-4) break;
    u = Math.min(1, Math.max(0, u - (X - p) / D));
  }
  return 3 * (1 - u) * u * u + u * u * u;
}
const turn = pts => pts.map(([x, y]) => [CO * x - SI * y, SI * x + CO * y]);
const SHAPES = [turn([[0, -1], [0.9, 0.65], [-0.9, 0.65]]), null,
                turn([[-0.75, -0.75], [0.75, 0.75], [0.75, -0.75], [-0.75, 0.75]]),
                turn([[-0.75, -0.75], [0.75, -0.75], [0.75, 0.75], [-0.75, 0.75]])];

export const FreshRipple = {
  setup() {
    const el = ref(null);
    let ctx, list = [], W = 0, H = 0, start = 0, raf = 0, ro = null, mo = null;
    const scheme = window.ccAppearance ? window.ccAppearance.scheme : matchMedia("(prefers-color-scheme: dark)");
    const still = matchMedia("(prefers-reduced-motion: reduce)");
    const clouds = () => [...el.value.parentElement.querySelectorAll(":scope > i")];

    // 符号的位置按云铺开以后的样子定：云正在放大时量到的矩形不算数，所以用 left、top 这些不受动画影响的值
    function layout() {
      const cv = el.value, d = Math.min(2, devicePixelRatio || 1);
      W = cv.clientWidth; H = cv.clientHeight;
      cv.width = W * d; cv.height = H * d;
      ctx.setTransform(d, 0, 0, d, 0, 0);
      const mid = clouds()[1], cs = getComputedStyle(mid), w = parseFloat(cs.width), h = parseFloat(cs.height);
      const shifted = cs.translate !== "none";   // 宽屏 translate 了 -50%，left、top 就是圆心；手机上是左上角
      const cx = parseFloat(cs.left) + (shifted ? 0 : w / 2), cy = parseFloat(cs.top) + (shifted ? 0 : h / 2), R = w / 2;
      list = [];
      const n = Math.ceil(R / STEP) + 1;
      for (let i = -n; i <= n; i++) for (let j = -n; j <= n; j++) {
        const u = i * STEP, v = j * STEP, x = cx + CO * u - SI * v, y = cy + SI * u + CO * v;
        if (x < -4 || x > W + 4 || y < -4 || y > H + 4) continue;
        const e = Math.hypot(x - cx, y - cy) / R;
        if (e >= 1) continue;
        const r = Math.sin(i * 12.9898 + j * 78.233) * 43758.5453;
        // jit：每个符号亮起的时刻错开一点，波的边界才不是一条整齐的圆
        list.push({ x, y, k: ((i + j) % 4 + 4) % 4, e, jit: (r - Math.floor(r) - 0.5) * 0.16, own: smooth((1 - e) / 0.45), base: 1.25 + 1.75 * (1 - e) });
      }
    }
    function shape(o, s) {
      const { x, y, k } = o;
      if (k === 1) { ctx.moveTo(x + 0.85 * s, y); ctx.arc(x, y, 0.85 * s, 0, 6.2832); return; }
      const p = SHAPES[k];
      if (k === 2) {
        ctx.moveTo(x + p[0][0] * s, y + p[0][1] * s); ctx.lineTo(x + p[1][0] * s, y + p[1][1] * s);
        ctx.moveTo(x + p[2][0] * s, y + p[2][1] * s); ctx.lineTo(x + p[3][0] * s, y + p[3][1] * s);
        return;
      }
      ctx.moveTo(x + p[0][0] * s, y + p[0][1] * s);
      for (let i = 1; i < p.length; i++) ctx.lineTo(x + p[i][0] * s, y + p[i][1] * s);
      ctx.closePath();
    }
    function flush(buckets, scale, color) {
      ctx.strokeStyle = color;
      buckets.forEach((b, i) => {
        if (!b.length) return;
        ctx.globalAlpha = (i + 1) * scale;
        ctx.beginPath();
        for (let n = 0; n < b.length; n += 2) shape(b[n], b[n + 1]);
        ctx.stroke();
      });
    }
    function draw(now) {
      const cv = el.value;
      if (!cv) return;
      const t = still.matches ? T + 9 : (now - start) / 1000 - DELAY;
      const box = cv.getBoundingClientRect(), peak = PEAK[scheme.matches ? "dark" : "light"];
      const live = clouds().map((c, i) => {
        const r = c.getBoundingClientRect();
        return { x: r.left + r.width / 2 - box.left, y: r.top + r.height / 2 - box.top, rx: r.width / 2, ry: r.height / 2,
                 a: peak[i] * parseFloat(getComputedStyle(c).opacity) };
      });
      const s = ease(t / T), env = smooth(s / 0.4), f0 = 1.2 * s - 0.12;
      const cuts = Array.from({ length: LEVELS }, () => []), tints = Array.from({ length: LEVELS }, () => []);
      for (const o of list) {
        let local = 0;
        for (const q of live) {
          if (!q.a || !q.rx) continue;
          const e = Math.hypot((o.x - q.x) / q.rx, (o.y - q.y) / q.ry);
          if (e < 1) local = Math.max(local, q.a * (1 - e));
        }
        if (local < 0.002) continue;
        const f = f0 + o.jit, dd = o.e - f, band = dd > 0 ? 0.3 : 0.22;
        const a = Math.exp(-dd * dd / (band * band)) * o.own * env, tr = smooth((f - o.e) / 0.3) * o.own * env;
        const size = o.base * (1 + a * 0.2);
        // 痕迹盖 55% 的底色；波峰处底色盖得更满，再上一层只比这里的云深一点的主题色
        const cut = Math.max(tr * 0.55, a > 0.03 ? Math.min(1, a * 1.5) : 0);
        if (cut > 0.01) cuts[Math.min(LEVELS - 1, Math.floor(cut * LEVELS))].push(o, size);
        if (a > 0.03) {
          const tint = Math.min(1, local * DEEPER * a);
          tints[Math.min(LEVELS - 1, Math.floor(tint * 2 * LEVELS))].push(o, size);
        }
      }
      ctx.clearRect(0, 0, W, H);
      ctx.lineWidth = 1; ctx.lineCap = "round"; ctx.lineJoin = "round";
      const cs = getComputedStyle(cv);
      flush(cuts, 1 / LEVELS, cs.getPropertyValue("--ripple-bg").trim() || cs.backgroundColor);
      flush(tints, 0.5 / LEVELS, cs.color);
      // 多画一小段：波走完时最后一朵云还没铺开
      raf = t < T + 0.3 ? requestAnimationFrame(draw) : 0;
      if (!raf) keep();
    }
    const redraw = () => { if (!raf) draw(performance.now()); };
    // 重画一遍要几十毫秒，几乎全花在描线上（一万多个符号：宽 1400 时一次 55～95ms，算位置只要 2～3ms）。
    // 宽屏开合侧边栏时画布变宽变窄，那一下就重画的话正好卡在平移动画的开头，新会话页开合就不如已有会话流畅。
    // 波走完以后痕迹是静止的，只跟画布尺寸、主题色、深浅色有关：每种尺寸画好一张就留一份（最多两份，开着、收着侧边栏各一），
    // 再换回这个尺寸直接贴上去，几毫秒。没留过的尺寸先不动画布：浏览器把旧的图按新的框拉伸，云的位置、宽窄都按区域的百分比定，
    // 横向拉伸以后正好还对得上；停下 300ms、平移放完了再按新尺寸重画
    const shots = new Map();
    const dpr = () => Math.min(2, devicePixelRatio || 1);
    const shotKey = (w, h) => `${w}x${h}@${dpr()}|${document.documentElement.dataset.theme}|${scheme.matches}`;
    function keep() {
      const cv = el.value, k = shotKey(W, H);
      if (!cv || shots.has(k)) return;
      if (shots.size >= 2) shots.delete(shots.keys().next().value);
      const c = document.createElement("canvas");
      c.width = cv.width; c.height = cv.height;
      c.getContext("2d").drawImage(cv, 0, 0);
      shots.set(k, c);
    }
    let settle = 0;
    const resized = () => {
      if (raf) return layout();   // 波还在走，下一帧照新尺寸画
      clearTimeout(settle);
      const cv = el.value, shot = shots.get(shotKey(cv.clientWidth, cv.clientHeight));
      if (shot) {
        layout();
        ctx.save(); ctx.setTransform(1, 0, 0, 1, 0, 0); ctx.drawImage(shot, 0, 0); ctx.restore();
        return;
      }
      settle = setTimeout(() => { layout(); redraw(); }, 300);
    };
    onMounted(() => {
      ctx = el.value.getContext("2d");
      layout();
      start = performance.now();
      raf = requestAnimationFrame(draw);
      ro = new ResizeObserver(resized);
      ro.observe(el.value);
      // 换主题色、深浅色时留下的痕迹跟着换。只看 data-theme：根上的类名（侧边栏常驻、按钮打底这些）一变就整张重画，开合侧边栏时白白多卡两下
      mo = new MutationObserver(redraw);
      mo.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
      scheme.addEventListener("change", redraw);
    });
    onUnmounted(() => {
      cancelAnimationFrame(raf); clearTimeout(settle);
      ro?.disconnect(); mo?.disconnect();
      scheme.removeEventListener("change", redraw);
    });
    return { el };
  },
  template: `<canvas ref="el" class="fresh-ripple"></canvas>`,
};
