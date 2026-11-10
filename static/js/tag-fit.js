// 侧边栏会话行第二行的标签放不下时，放不下的那几个缩成 6px、标签色点色的小点。
// 按实际宽度量：标签那一块（.side-tags）占满分身计数和花费之间的空当，标签从左往右排，排得下的写全，
// 从第一个排不下的起后面的都缩成小点（后面那几个点照样算进去，保证都露得出来；顺序不乱，后面短的也照样缩）。
// 侧边栏宽度变了 ResizeObserver 重算（它第一次观察时就回调一次，在画出来之前，所以刚打开时不会先露出整行字再缩），标签变了（绑定的值换了）重算。
// 每个标签写全时多宽用一颗看不见的量尺量（同样的 .side-tags .tag 字号，不带内边距），按文字记着；字体加载完换了字形就清掉重量。
// 写全和小点之间的变化是 .tag.shrunk 的过渡（style.css），绑定的值是这一行的标签数组
const GAP = 4, PAD = 6, DOT = 6;   // 同 style.css：.side-tags 的间隔、.tag 左右内边距、.tag.shrunk 小点的直径
const widths = new Map();
const boxes = new Set();
let ruler = null;

function measure(text) {
  let w = widths.get(text);
  if (w != null) return w;
  if (!ruler) {
    const box = document.createElement('div');
    box.className = 'side-tags tag-ruler';
    box.setAttribute('aria-hidden', 'true');
    ruler = document.createElement('span');
    ruler.className = 'tag';
    box.appendChild(ruler);
    document.body.appendChild(box);
  }
  ruler.textContent = text;
  w = ruler.getBoundingClientRect().width;
  if (w) widths.set(text, w);   // 量出 0（还没排版、被隐藏）不记，下次再量
  return w;
}

function apply(box, room) {
  if (!room) return;
  const tags = [...box.children].filter(e => e.classList.contains('tag'));
  const full = tags.map(t => Math.ceil(measure(t.textContent) + 2 * PAD));
  let used = 0, cut = tags.length;
  for (let i = 0; i < tags.length; i++) {
    const gap = i ? GAP : 0, rest = (tags.length - i - 1) * (GAP + DOT);   // 后面的都缩成小点也得放得下
    if (used + gap + full[i] + rest > room + 0.5) { cut = i; break; }
    used += gap + full[i];
  }
  tags.forEach((t, i) => {
    t.style.setProperty('--tw', full[i] + 'px');
    t.classList.toggle('shrunk', i >= cut);
  });
}

const ro = typeof ResizeObserver === 'function'
  ? new ResizeObserver(es => es.forEach(e => apply(e.target, e.contentRect.width))) : null;

document.fonts?.addEventListener?.('loadingdone', () => {
  widths.clear();
  boxes.forEach(b => apply(b, b.clientWidth));
});

export const tagFit = {
  mounted(el, { value }) {
    el._tags = (value || []).join('\n');
    boxes.add(el);
    if (ro) ro.observe(el);
    else apply(el, el.clientWidth);
  },
  updated(el, { value }) {
    const key = (value || []).join('\n');
    if (key === el._tags) return;   // 整页每次重画都会走到这里，标签没变不用量
    el._tags = key;
    apply(el, el.clientWidth);
  },
  unmounted(el) {
    boxes.delete(el);
    ro?.unobserve(el);
  },
};
