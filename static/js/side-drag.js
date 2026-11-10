// 电脑上把侧边栏「最近」里的会话拖进分组、拖回「最近」（手机上不拖，只用会话菜单里的「移到分组」）。
// 不用浏览器自带的拖放：Firefox 里按钮拖不起来，拖的影子也改不了样子。自己跟着鼠标走：按下以后挪过 6px 才算拖，
// 拖的时候原来那一行变淡、鼠标旁边浮一颗写着会话名的药丸，指到的组（标题或展开的内容，data-drop 写组 id）、
// 「最近」里的行（data-drop 写 out）垫主题色浅底；松手落在别的地方就挪过去，落在原处、空白处什么都不做。拖过的那一下松手不算点开会话。
// 绑定的值是 { s: 侧边栏的行, drop: (行, 组 id 或 null) => … }，不能拖（子会话、置顶的、后端不认分组）时给 null
const MOVE_AT = 6;

let drag = null;   // { s, drop, el, ghost, x, y, on, target }

function cleanup(drop) {
  if (!drag) return;
  const d = drag;
  drag = null;
  d.el.classList.remove('side-dragging');
  d.target?.classList.remove('drop-on');
  document.documentElement.classList.remove('side-drag-on');
  removeEventListener('pointermove', onMove, true);
  removeEventListener('pointerup', onUp, true);
  removeEventListener('keydown', onKey, true);
  if (d.ghost) {
    const g = d.ghost;
    g.animate([{ opacity: 1 }, { opacity: 0, transform: `${g.style.transform} scale(0.9)` }], { duration: 140, easing: 'ease-in' })
      .finished.catch(() => {}).then(() => g.remove());
  }
  if (!d.on) return;
  // 拖过：吞掉松手后跟着来的那次点击（不然就当点开了这个会话）；松在窗口外面就没有这次点击，过一会儿撤掉，不吞下一次真的点击
  const swallow = e => { e.stopPropagation(); e.preventDefault(); removeEventListener('click', swallow, true); };
  addEventListener('click', swallow, true);
  setTimeout(() => removeEventListener('click', swallow, true), 300);
  if (!drop || !d.target) return;
  const to = d.target.dataset.drop === 'out' ? null : d.target.dataset.drop;
  if ((to || null) !== (d.s.group || null)) d.drop(d.s, to);
}

function place(x, y) {
  drag.ghost.style.transform = `translate(${x + 14}px, ${y + 10}px)`;
}

function onMove(e) {
  if (!drag) return;
  if (!drag.on) {
    if (Math.hypot(e.clientX - drag.x, e.clientY - drag.y) < MOVE_AT) return;
    drag.on = true;
    getSelection()?.removeAllRanges();
    document.documentElement.classList.add('side-drag-on');
    drag.el.classList.add('side-dragging');
    const g = drag.ghost = document.createElement('div');
    g.className = 'side-drag-ghost';
    g.textContent = drag.el.querySelector('.side-title')?.textContent.trim() || '会话';
    document.body.appendChild(g);
    g.animate([{ opacity: 0 }, { opacity: 1 }], { duration: 120, easing: 'ease-out' });
  }
  place(e.clientX, e.clientY);
  const hit = document.elementFromPoint(e.clientX, e.clientY)?.closest('.side [data-drop]');
  // 一个组的标题和展开的内容是两个元素，指到哪个都算这个组：亮的是标题（展开着时内容也一起亮，由样式管）
  const t = hit && (hit.dataset.drop === 'out' ? hit : document.querySelector(`.side .side-grp-head[data-drop="${hit.dataset.drop}"]`) || hit);
  if (t === drag.target) return;
  drag.target?.classList.remove('drop-on');
  drag.target = t || null;
  t?.classList.add('drop-on');
}

const onUp = () => cleanup(true);
const onKey = e => { if (e.key === 'Escape') { e.stopPropagation(); cleanup(false); } };

export const groupDrag = {
  mounted(el, b) {
    el._groupDrag = b.value;
    el.addEventListener('pointerdown', e => {
      const v = el._groupDrag;
      if (!v || e.pointerType !== 'mouse' || e.button !== 0 || drag || e.target.closest('.side-more')) return;
      drag = { s: v.s, drop: v.drop, el, ghost: null, x: e.clientX, y: e.clientY, on: false, target: null };
      addEventListener('pointermove', onMove, true);
      addEventListener('pointerup', onUp, true);
      addEventListener('keydown', onKey, true);
    });
  },
  updated(el, b) { el._groupDrag = b.value; },
  unmounted(el) { if (drag?.el === el) cleanup(false); },
};
