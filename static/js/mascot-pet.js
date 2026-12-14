// 桌面宠物看板娘（mascot-pet.js）：仅由 xxlb.js 在 Live2D 启用时按需动态加载。
// 采用液态玻璃（Liquid Glass）快捷控制台 + 新会话页自动避让 + 任务完工气泡提醒；
// 完全复用 xxlb.js 的单 WebGL 离屏渲染器与主题换色滤镜，不额外引入任何模型或二进制素材。

const THEME_PALETTE = {
  light: {
    green:  { strong: '#3b915d', soft: '#d9f2e3', name: '绿色' },
    blue:   { strong: '#2f7bc4', soft: '#d9e8f7', name: '蓝色' },
    purple: { strong: '#7a55c9', soft: '#e6ddf7', name: '紫色' },
    teal:   { strong: '#22857f', soft: '#d5f0ef', name: '青色' },
    pink:   { strong: '#c2497f', soft: '#f9dde8', name: '粉色' },
    amber:  { strong: '#b8672c', soft: '#fae4d3', name: '橙色' },
  },
  dark: {
    green:  { strong: '#6bbd89', soft: '#24473a', name: '绿色' },
    blue:   { strong: '#6bb0e8', soft: '#1e3a52', name: '蓝色' },
    purple: { strong: '#a98ae8', soft: '#33294d', name: '紫色' },
    teal:   { strong: '#5fc8c2', soft: '#1d3d3c', name: '青色' },
    pink:   { strong: '#e88ab5', soft: '#4a2233', name: '粉色' },
    amber:  { strong: '#e79a63', soft: '#4a2f1e', name: '橙色' },
  },
};

const DEFAULT_THEMES = { green: '绿', blue: '蓝', purple: '紫', teal: '青', pink: '粉', amber: '橙' };

const SVG = {
  sliders: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><path d="M2.5 4.5h7.5m2.5 0h1M2.5 8h2.5m2.5 0h6M2.5 11.5h6m2.5 0h2.5"/><circle cx="11.2" cy="4.5" r="1.4" fill="currentColor" stroke="none"/><circle cx="6.2" cy="8" r="1.4" fill="currentColor" stroke="none"/><circle cx="9.8" cy="11.5" r="1.4" fill="currentColor" stroke="none"/></svg>',
  minus: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true"><path d="M4 8h8"/></svg>',
  close: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" aria-hidden="true"><path d="M4.5 4.5l7 7M11.5 4.5l-7 7"/></svg>',
  auto: '<svg viewBox="0 0 16 16" fill="none" aria-hidden="true"><circle cx="8" cy="8" r="5.3" stroke="currentColor" stroke-width="1.4"/><path d="M8 2.7a5.3 5.3 0 0 1 0 10.6V2.7Z" fill="currentColor"/></svg>',
  sun: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" aria-hidden="true"><circle cx="8" cy="8" r="2.7"/><path d="M8 1.9v1.5M8 12.6v1.5M1.9 8h1.5M12.6 8h1.5M3.7 3.7l1.05 1.05M11.25 11.25l1.05 1.05M12.3 3.7l-1.05 1.05M4.75 11.25L3.7 12.3"/></svg>',
  moon: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12.7 9.9A5.2 5.2 0 0 1 6.1 3.3a5.4 5.4 0 1 0 6.6 6.6Z"/></svg>',
  check: '<svg viewBox="0 0 14 14" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.2 7.3l2.5 2.5 5.1-5.4"/></svg>',
  aura: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 2.2l1.25 3.35L12.6 6.8 9.25 8.05 8 11.4 6.75 8.05 3.4 6.8l3.35-1.25L8 2.2Z"/><path d="M12.6 11.1l.45 1.25 1.25.45-1.25.45-.45 1.25-.45-1.25-1.25-.45 1.25-.45.45-1.25Z" fill="currentColor" stroke="none"/></svg>',
  persona: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3.2 6.8c0-2.6 2.15-4.5 4.8-4.5s4.8 1.9 4.8 4.5v1.6c0 2.75-2.15 4.9-4.8 4.9s-4.8-2.15-4.8-4.9V6.8Z"/><path d="M6.1 8.1h.01M9.9 8.1h.01" stroke-width="2"/><path d="M6.6 10.3c.42.42.9.6 1.4.6s.98-.18 1.4-.6"/></svg>',
  shrink: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2.5" y="2.5" width="11" height="11" rx="3"/><path d="M5.5 8h5"/></svg>',
  reset: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12.7 7.6A4.9 4.9 0 1 1 11.3 4.3"/><path d="M11.8 2.2v2.7H9.1"/></svg>',
  power: '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><path d="M8 2.4v4.7M4.8 4.4a4.9 4.9 0 1 0 6.4 0"/></svg>',
};

const DARK_TOKENS = `
  --lg-text:#f3f6fb;
  --lg-muted:#a7b2c3;
  --lg-bg:linear-gradient(155deg,rgb(34 38 48 / 0.56) 0%,rgb(18 20 27 / 0.46) 54%,rgb(28 32 42 / 0.54) 100%);
  --lg-pill-bg:linear-gradient(150deg,rgb(36 40 50 / 0.58) 0%,rgb(18 20 27 / 0.48) 100%);
  --lg-blur:blur(34px) saturate(1.9) contrast(1.08);
  --lg-pill-blur:blur(28px) saturate(1.85) contrast(1.06);
  --lg-rim:linear-gradient(135deg,rgb(255 255 255 / 0.36) 0%,rgb(255 255 255 / 0.08) 36%,rgb(255 255 255 / 0.02) 56%,rgb(255 255 255 / 0.20) 100%);
  --lg-border-hair:rgb(255 255 255 / 0.08);
  --lg-inset:inset 0 1px 0 rgb(255 255 255 / 0.20),inset 0 -1px 0 rgb(0 0 0 / 0.34);
  --lg-card-shadow:0 28px 64px -14px rgb(0 0 0 / 0.72),0 10px 26px -8px rgb(0 0 0 / 0.48),0 1px 2px rgb(0 0 0 / 0.40),var(--lg-inset);
  --lg-pill-shadow:0 14px 34px -8px rgb(0 0 0 / 0.60),0 4px 12px -2px rgb(0 0 0 / 0.38),inset 0 1px 0 rgb(255 255 255 / 0.18);
  --lg-well:linear-gradient(180deg,rgb(255 255 255 / 0.075),rgb(255 255 255 / 0.035));
  --lg-well-border:rgb(255 255 255 / 0.09);
  --lg-well-inset:inset 0 1px 0 rgb(255 255 255 / 0.11),inset 0 -1px 0 rgb(0 0 0 / 0.24);
  --lg-seg-on:linear-gradient(180deg,rgb(255 255 255 / 0.22),rgb(255 255 255 / 0.11));
  --lg-seg-on-shadow:0 4px 12px -3px rgb(0 0 0 / 0.45),inset 0 1px 0 rgb(255 255 255 / 0.28);
  --lg-div:rgb(255 255 255 / 0.10);
  --lg-hover:rgb(255 255 255 / 0.10);
  --lg-btn-bg:rgb(255 255 255 / 0.065);
  --lg-ring-cut:rgb(24 27 34 / 0.90);
`;

const PET_CSS = `
/* Liquid Glass 液态玻璃变量（同时兼容系统深浅色与独立 data-appearance 属性） */
#cc-pet,#cc-pet-console,#cc-pet-toast{
  --lg-text:#111722;
  --lg-muted:#475467;
  --lg-bg:linear-gradient(155deg,rgb(255 255 255 / 0.64) 0%,rgb(246 250 255 / 0.48) 52%,rgb(255 255 255 / 0.60) 100%);
  --lg-pill-bg:linear-gradient(150deg,rgb(255 255 255 / 0.66) 0%,rgb(245 249 255 / 0.50) 100%);
  --lg-blur:blur(32px) saturate(2.1) brightness(1.06);
  --lg-pill-blur:blur(26px) saturate(2.05) brightness(1.05);
  --lg-rim:linear-gradient(135deg,rgb(255 255 255 / 0.96) 0%,rgb(255 255 255 / 0.24) 34%,rgb(255 255 255 / 0.06) 54%,rgb(255 255 255 / 0.58) 100%);
  --lg-border-hair:rgb(15 23 42 / 0.08);
  --lg-inset:inset 0 1.5px 0 rgb(255 255 255 / 0.88),inset 0 -1px 0 rgb(15 23 42 / 0.05);
  --lg-card-shadow:0 24px 56px -14px rgb(15 23 42 / 0.22),0 10px 24px -8px rgb(15 23 42 / 0.11),0 1px 3px rgb(15 23 42 / 0.06),var(--lg-inset);
  --lg-pill-shadow:0 12px 30px -8px rgb(15 23 42 / 0.18),0 3px 10px -2px rgb(15 23 42 / 0.09),inset 0 1px 0 rgb(255 255 255 / 0.86);
  --lg-well:linear-gradient(180deg,rgb(255 255 255 / 0.42),rgb(255 255 255 / 0.26));
  --lg-well-border:rgb(15 23 42 / 0.075);
  --lg-well-inset:inset 0 1px 0 rgb(255 255 255 / 0.62),inset 0 -1px 0 rgb(15 23 42 / 0.03);
  --lg-seg-on:linear-gradient(180deg,rgb(255 255 255 / 0.94),rgb(255 255 255 / 0.72));
  --lg-seg-on-shadow:0 3px 10px -3px rgb(15 23 42 / 0.16),0 1px 2px rgb(15 23 42 / 0.08),inset 0 1px 0 rgb(255 255 255 / 1);
  --lg-div:rgb(15 23 42 / 0.08);
  --lg-hover:rgb(15 23 42 / 0.065);
  --lg-btn-bg:rgb(255 255 255 / 0.44);
  --lg-ring-cut:rgb(255 255 255 / 0.92);
}
@media (prefers-color-scheme: dark){
  :root:not([data-appearance="light"]) #cc-pet,
  :root:not([data-appearance="light"]) #cc-pet-console,
  :root:not([data-appearance="light"]) #cc-pet-toast{${DARK_TOKENS}}
}
:root[data-appearance="dark"] #cc-pet,
:root[data-appearance="dark"] #cc-pet-console,
:root[data-appearance="dark"] #cc-pet-toast{${DARK_TOKENS}}

#cc-pet{
  position:fixed;z-index:21;isolation:isolate;width:var(--size);height:var(--size);
  user-select:none;pointer-events:none;
}
#cc-pet[hidden],#cc-pet [hidden],#cc-pet-console[hidden],#cc-pet-console [hidden]{display:none!important}
#cc-pet.appearing .pet-face{animation:ccPetAppear .28s cubic-bezier(0.22,1,0.36,1) both}
#cc-pet button,#cc-pet-console button{
  appearance:none;border:0;background:none;padding:0;cursor:pointer;font:inherit;
  color:var(--lg-text);pointer-events:auto;touch-action:manipulation;box-sizing:border-box;
}
#cc-pet .pet-face{
  display:block;width:100%;height:100%;touch-action:none;cursor:grab;
  -webkit-touch-callout:none;transform-origin:50% 94%;border-radius:46%;
}
#cc-pet canvas{
  width:100%;height:100%;display:block;pointer-events:none;
  filter:drop-shadow(0 6px 9px rgb(15 23 42 / 0.16));
}

/* 共享液态玻璃胶囊表面（气泡、悬停入口、运行中徽章、最小化圆球） */
#cc-pet .pet-note,#cc-pet .pet-dock,#cc-pet .pet-work,#cc-pet.mini .pet-face{
  position:absolute;display:flex;align-items:center;justify-content:center;
  background:var(--lg-pill-bg);border:1px solid var(--lg-border-hair);
  backdrop-filter:var(--lg-pill-blur);-webkit-backdrop-filter:var(--lg-pill-blur);
  box-shadow:var(--lg-pill-shadow);border-radius:999px;
}
#cc-pet .pet-dock::before,#cc-pet .pet-work::before,#cc-pet.mini .pet-face::before{
  content:'';position:absolute;inset:-1px;border-radius:inherit;padding:1.15px;pointer-events:none;
  background:var(--lg-rim);
  -webkit-mask:linear-gradient(#fff 0 0) content-box,linear-gradient(#fff 0 0);
  -webkit-mask-composite:xor;mask-composite:exclude;
}

/* 完工提醒与互动气泡 */
#cc-pet .pet-note{
  font-size:13.5px;font-weight:520;line-height:21px;padding:9px 14px;color:var(--lg-text);
  white-space:nowrap;width:max-content;max-width:min(316px,92vw);border-radius:17px;
  animation:ccPetIn .24s cubic-bezier(0.22,1,0.36,1);transition:opacity .2s,border-color .16s;
  transform-origin:var(--tip) bottom;
}
#cc-pet .pet-note:hover{border-color:var(--me-strong)}
#cc-pet .pet-note b{min-width:0;color:var(--me-strong);overflow:hidden;text-overflow:ellipsis;font-weight:650}
#cc-pet .pet-note:after{
  position:absolute;content:'';background:color-mix(in srgb,var(--panel) 78%,transparent);width:10px;height:10px;bottom:-6px;
  left:calc(var(--tip) - 5px);border:solid var(--lg-border-hair);border-width:0 1px 1px 0;
  transform:rotate(45deg);border-radius:0 0 3px 0;
}
#cc-pet .pet-note.below:after{bottom:auto;top:-6px;transform:rotate(225deg)}
#cc-pet .pet-note.leaving{opacity:0}

/* 克制的悬停双丸快捷栏 */
#cc-pet .pet-dock{
  bottom:-2px;padding:3px;gap:2px;height:33px;box-sizing:border-box;
  opacity:0;transform:translateY(5px) scale(0.96);visibility:hidden;pointer-events:none;
  transition:opacity .18s ease,transform .2s cubic-bezier(0.22,1,0.36,1),visibility .18s;
}
#cc-pet:not(.mini):is(:hover,:focus-within,.console-open) .pet-dock{
  visibility:visible;opacity:1;transform:none;pointer-events:auto;
}
#cc-pet.dragging .pet-dock{opacity:0!important;visibility:hidden!important;pointer-events:none!important}
#cc-pet.dragging .pet-face{cursor:grabbing}
#cc-pet .pet-dock button{
  display:inline-flex;align-items:center;justify-content:center;gap:5px;
  height:25px;border-radius:999px;font-size:12px;font-weight:600;line-height:1;
  color:var(--lg-text);transition:background .15s,color .15s,transform .12s,box-shadow .15s;
}
#cc-pet .pet-dock .pet-dock-ctl{padding:0 11px 0 9px}
#cc-pet .pet-dock .pet-dock-ctl svg{width:13px;height:13px;color:var(--me-strong);flex:none}
#cc-pet .pet-dock .pet-dock-min{width:25px;color:var(--lg-muted)}
#cc-pet .pet-dock .pet-dock-min svg{width:13px;height:13px}
#cc-pet .pet-dock .pet-dock-sep{width:1px;height:12px;background:var(--lg-div);flex:none}
#cc-pet .pet-dock button:hover{background:var(--lg-hover)}
#cc-pet .pet-dock .pet-dock-min:hover{color:var(--lg-text)}
#cc-pet.console-open .pet-dock .pet-dock-ctl{
  background:color-mix(in srgb,var(--me-strong) 18%,transparent);
  color:var(--me-strong);
  box-shadow:inset 0 1px 0 rgb(255 255 255 / 0.45);
}
#cc-pet .pet-dock button:active{transform:scale(0.95)}

/* 运行状态指示丸 */
#cc-pet .pet-work{
  bottom:35px;left:50%;transform:translateX(-50%);gap:6px;white-space:nowrap;
  padding:4px 11px;color:var(--me-strong);font:600 11px/15px system-ui,sans-serif;
  transition:bottom .18s ease;
}
#cc-pet:not(:hover):not(:focus-within):not(.console-open):not(.mini) .pet-work{bottom:2px}
#cc-pet .pet-work i{background:currentColor;border-radius:50%;width:6px;height:6px;animation:ccPetPulse 1.5s ease-in-out infinite}
#cc-pet.working:not(.mini) canvas{animation:ccPetWork 2.2s ease-in-out infinite}
#cc-pet.mini .pet-face{cursor:pointer;overflow:hidden;background:color-mix(in srgb,var(--me) 74%,transparent)}
#cc-pet.mini .pet-work{bottom:-2px;left:86%;padding:3px}
#cc-pet.mini .pet-work span{display:none}

/* 液态玻璃快捷控制台浮层 */
#cc-pet-console{
  position:fixed;z-index:22;width:266px;box-sizing:border-box;pointer-events:auto;user-select:none;
  padding:13px 13px 12px;border-radius:22px;isolation:isolate;
  background:var(--lg-bg);border:1px solid var(--lg-border-hair);
  backdrop-filter:var(--lg-blur);-webkit-backdrop-filter:var(--lg-blur);
  box-shadow:var(--lg-card-shadow);
  color:var(--lg-text);font-family:system-ui,-apple-system,"PingFang SC","Noto Sans CJK SC",sans-serif;
  display:flex;flex-direction:column;gap:11px;
  transform-origin:var(--pc-ox,100%) var(--pc-oy,100%);
  animation:ccPcOpen .22s cubic-bezier(0.22,1,0.36,1);
}
#cc-pet-console::before{
  content:'';position:absolute;inset:-1px;border-radius:inherit;padding:1.25px;pointer-events:none;z-index:2;
  background:var(--lg-rim);
  -webkit-mask:linear-gradient(#fff 0 0) content-box,linear-gradient(#fff 0 0);
  -webkit-mask-composite:xor;mask-composite:exclude;
}
#cc-pet-console::after{
  content:'';position:absolute;left:14px;right:14px;top:1px;height:36%;border-radius:18px 18px 40% 40%;
  pointer-events:none;z-index:0;
  background:linear-gradient(180deg,rgb(255 255 255 / 0.30) 0%,rgb(255 255 255 / 0.0) 100%);
}
@media (prefers-color-scheme: dark){
  :root:not([data-appearance="light"]) #cc-pet-console::after{
    background:linear-gradient(180deg,rgb(255 255 255 / 0.08) 0%,rgb(255 255 255 / 0.0) 100%);
  }
}
:root[data-appearance="dark"] #cc-pet-console::after{
  background:linear-gradient(180deg,rgb(255 255 255 / 0.08) 0%,rgb(255 255 255 / 0.0) 100%);
}
#cc-pet-console > *{position:relative;z-index:1}

#cc-pet-console .pc-head{
  display:flex;align-items:center;justify-content:space-between;padding:0 3px;
}
#cc-pet-console .pc-title{
  display:inline-flex;align-items:center;gap:7px;font-size:12.5px;font-weight:700;
  letter-spacing:.02em;color:var(--lg-text);
}
#cc-pet-console .pc-dot{
  width:7px;height:7px;border-radius:50%;background:var(--me-strong);
  box-shadow:0 0 0 3px color-mix(in srgb,var(--me-strong) 22%,transparent),0 0 8px color-mix(in srgb,var(--me-strong) 45%,transparent);
}
#cc-pet-console.working .pc-dot{animation:ccPetPulse 1.5s ease-in-out infinite}
#cc-pet-console .pc-x{
  width:24px;height:24px;border-radius:50%;display:inline-flex;align-items:center;justify-content:center;
  color:var(--lg-muted);transition:background .15s,color .15s;
}
#cc-pet-console .pc-x svg{width:13px;height:13px}
#cc-pet-console .pc-x:hover{background:var(--lg-hover);color:var(--lg-text)}

#cc-pet-console .pc-sec{display:flex;flex-direction:column;gap:6px}
#cc-pet-console .pc-sec-hd{
  display:flex;align-items:center;justify-content:space-between;padding:0 3px;
  font-size:11px;font-weight:650;color:var(--lg-muted);letter-spacing:.02em;
}
#cc-pet-console .pc-sec-val{color:var(--me-strong);font-weight:700;font-size:11px}

/* 明暗三段液态滑块（仅当页面存在外观控制器时显示） */
#cc-pet-console .pc-seg{
  display:grid;grid-template-columns:repeat(3,1fr);gap:2px;padding:3px;border-radius:13px;
  background:var(--lg-well);border:1px solid var(--lg-well-border);box-shadow:var(--lg-well-inset);
}
#cc-pet-console .pc-seg button{
  display:inline-flex;align-items:center;justify-content:center;gap:5px;
  height:30px;border-radius:10px;font-size:12px;font-weight:580;color:var(--lg-muted);
  transition:background .18s ease,color .16s ease,box-shadow .18s ease,transform .12s;
}
#cc-pet-console .pc-seg button svg{width:13px;height:13px;flex:none;opacity:.86;transition:color .16s,opacity .16s}
#cc-pet-console .pc-seg button:hover:not(.on){color:var(--lg-text);background:var(--lg-hover)}
#cc-pet-console .pc-seg button.on{
  background:var(--lg-seg-on);color:var(--lg-text);font-weight:700;box-shadow:var(--lg-seg-on-shadow);
}
#cc-pet-console .pc-seg button.on svg{color:var(--me-strong);opacity:1}

/* 6 主题色宝石玻璃珠 */
#cc-pet-console .pc-swatches{
  display:flex;align-items:center;justify-content:space-between;padding:4.5px 5px;
  border-radius:13px;background:var(--lg-well);border:1px solid var(--lg-well-border);box-shadow:var(--lg-well-inset);
}
#cc-pet-console .pc-sw{
  position:relative;width:30px;height:30px;border-radius:50%;
  display:inline-flex;align-items:center;justify-content:center;
  transition:transform .16s cubic-bezier(0.22,1,0.36,1);
}
#cc-pet-console .pc-sw i{
  position:relative;width:23px;height:23px;border-radius:50%;overflow:hidden;
  display:inline-flex;align-items:center;justify-content:center;
  background:radial-gradient(circle at 34% 26%,color-mix(in srgb,var(--sw) 55%,#fff) 0%,var(--sw) 56%,color-mix(in srgb,var(--sw) 78%,#0a101d) 100%);
  box-shadow:inset 0 1px 1.5px rgb(255 255 255 / 0.65),inset 0 -2px 3px rgb(0 0 0 / 0.18),0 3px 7px -2px color-mix(in srgb,var(--sw) 52%,transparent);
  transition:box-shadow .18s ease,transform .16s ease;
  color:#fff;
}
#cc-pet-console .pc-sw i::before{
  content:'';position:absolute;top:2.5px;left:4.5px;width:8.5px;height:4.5px;border-radius:50%;
  background:linear-gradient(180deg,rgb(255 255 255 / 0.85),rgb(255 255 255 / 0.08));
  transform:rotate(-24deg);pointer-events:none;
}
@media (prefers-color-scheme: dark){
  :root:not([data-appearance="light"]) #cc-pet-console .pc-sw i{
    background:radial-gradient(circle at 34% 26%,color-mix(in srgb,var(--sw) 70%,#fff) 0%,var(--sw) 60%,color-mix(in srgb,var(--sw) 66%,#05070d) 100%);
    box-shadow:inset 0 1px 1.5px rgb(255 255 255 / 0.55),inset 0 -2px 4px rgb(0 0 0 / 0.34),0 3px 8px -2px color-mix(in srgb,var(--sw) 48%,transparent);
    color:#0e131a;
  }
}
:root[data-appearance="dark"] #cc-pet-console .pc-sw i{
  background:radial-gradient(circle at 34% 26%,color-mix(in srgb,var(--sw) 70%,#fff) 0%,var(--sw) 60%,color-mix(in srgb,var(--sw) 66%,#05070d) 100%);
  box-shadow:inset 0 1px 1.5px rgb(255 255 255 / 0.55),inset 0 -2px 4px rgb(0 0 0 / 0.34),0 3px 8px -2px color-mix(in srgb,var(--sw) 48%,transparent);
  color:#0e131a;
}
#cc-pet-console .pc-sw i svg{position:relative;z-index:1;width:11px;height:11px;opacity:0;transform:scale(0.6);transition:opacity .15s,transform .18s cubic-bezier(0.22,1,0.36,1)}
#cc-pet-console .pc-sw:hover{transform:translateY(-2px) scale(1.04)}
#cc-pet-console .pc-sw:hover i{box-shadow:inset 0 1px 1.5px rgb(255 255 255 / 0.72),0 5px 12px -2px color-mix(in srgb,var(--sw) 62%,transparent)}
#cc-pet-console .pc-sw.on i{
  box-shadow:0 0 0 2px var(--lg-ring-cut),0 0 0 3.9px var(--sw),0 4px 11px -2px color-mix(in srgb,var(--sw) 58%,transparent),inset 0 1px 1.5px rgb(255 255 255 / 0.7);
}
#cc-pet-console .pc-sw.on i svg{opacity:1;transform:scale(1)}

/* 功能开关区 */
#cc-pet-console .pc-switches{
  display:flex;flex-direction:column;border-radius:14px;
  background:var(--lg-well);border:1px solid var(--lg-well-border);box-shadow:var(--lg-well-inset);
  padding:1px 11px;
}
#cc-pet-console .pc-sw-row{
  display:flex;align-items:center;justify-content:space-between;gap:10px;
  height:36px;cursor:pointer;font-size:12.5px;font-weight:560;color:var(--lg-text);
  position:relative;
}
#cc-pet-console .pc-sw-row + .pc-sw-row{border-top:1px solid var(--lg-div)}
#cc-pet-console .pc-sw-row.busy{opacity:.6;cursor:wait}
#cc-pet-console .pc-sw-lbl{display:inline-flex;align-items:center;gap:8px;min-width:0}
#cc-pet-console .pc-sw-lbl svg{width:14px;height:14px;color:var(--lg-muted);flex:none;transition:color .16s}
#cc-pet-console .pc-sw-row:has(input:checked) .pc-sw-lbl svg{color:var(--me-strong)}
#cc-pet-console .pc-sw-row input{position:absolute;opacity:0;width:0;height:0;pointer-events:none}
#cc-pet-console .pc-toggle{
  position:relative;flex:none;width:36px;height:20px;border-radius:999px;
  background:color-mix(in srgb,var(--lg-text) 16%,transparent);
  box-shadow:inset 0 1px 2px rgb(0 0 0 / 0.14);
  transition:background .18s ease,box-shadow .18s ease;
}
#cc-pet-console .pc-toggle::after{
  content:'';position:absolute;top:2px;left:2px;width:16px;height:16px;border-radius:50%;
  background:linear-gradient(180deg,#ffffff 0%,#f1f5f9 100%);
  box-shadow:0 2px 5px rgb(0 0 0 / 0.24),inset 0 1px 0 #fff;
  transition:transform .2s cubic-bezier(0.22,1,0.36,1);
}
#cc-pet-console .pc-sw-row input:checked + .pc-toggle{
  background:var(--me-strong);
  box-shadow:inset 0 1px 1px rgb(255 255 255 / 0.28),0 2px 8px -2px color-mix(in srgb,var(--me-strong) 55%,transparent);
}
#cc-pet-console .pc-sw-row input:checked + .pc-toggle::after{transform:translateX(16px)}
#cc-pet-console .pc-sw-row input:focus-visible + .pc-toggle{outline:2px solid var(--me-strong);outline-offset:2px}

/* 底部快捷操作 */
#cc-pet-console .pc-foot{
  display:grid;grid-template-columns:1fr 1fr 1.24fr;gap:6px;
  padding-top:9px;border-top:1px solid var(--lg-div);
}
#cc-pet-console .pc-foot button{
  display:inline-flex;align-items:center;justify-content:center;gap:4px;
  height:30px;border-radius:10px;font-size:11.5px;font-weight:600;color:var(--lg-muted);
  background:var(--lg-btn-bg);border:1px solid var(--lg-well-border);
  box-shadow:inset 0 1px 0 rgb(255 255 255 / 0.42);
  transition:background .15s,color .15s,border-color .15s,transform .12s;
}
@media (prefers-color-scheme: dark){
  :root:not([data-appearance="light"]) #cc-pet-console .pc-foot button{box-shadow:inset 0 1px 0 rgb(255 255 255 / 0.10)}
}
:root[data-appearance="dark"] #cc-pet-console .pc-foot button{box-shadow:inset 0 1px 0 rgb(255 255 255 / 0.10)}
#cc-pet-console .pc-foot button svg{width:12.5px;height:12.5px;flex:none}
#cc-pet-console .pc-foot button:hover{background:var(--lg-hover);color:var(--lg-text)}
#cc-pet-console .pc-foot button:active{transform:scale(0.96)}
#cc-pet-console .pc-foot .pc-act-off:hover{background:var(--tint-err);color:var(--err);border-color:color-mix(in srgb,var(--err) 28%,transparent)}

#cc-pet button:focus-visible,#cc-pet-console button:focus-visible{outline:2px solid var(--me-strong);outline-offset:2px}

/* 关闭后 5 秒液态玻璃撤销条 */
#cc-pet-toast{
  position:fixed;z-index:24;right:18px;bottom:20px;max-width:min(496px,calc(100vw - 24px));
  box-sizing:border-box;display:flex;align-items:center;gap:10px;
  padding:10px 12px 11px 14px;border-radius:18px;overflow:hidden;isolation:isolate;
  background:var(--lg-bg);border:1px solid var(--lg-border-hair);
  backdrop-filter:var(--lg-blur);-webkit-backdrop-filter:var(--lg-blur);
  box-shadow:var(--lg-card-shadow);
  color:var(--lg-text);font:13px/1.42 system-ui,-apple-system,"PingFang SC","Noto Sans CJK SC",sans-serif;
  animation:ccPcOpen .24s cubic-bezier(0.22,1,0.36,1);
  transition:opacity .2s ease,transform .2s ease;
}
#cc-pet-toast::before{
  content:'';position:absolute;inset:-1px;border-radius:inherit;padding:1.2px;pointer-events:none;
  background:var(--lg-rim);
  -webkit-mask:linear-gradient(#fff 0 0) content-box,linear-gradient(#fff 0 0);
  -webkit-mask-composite:xor;mask-composite:exclude;
}
#cc-pet-toast.leaving{opacity:0;transform:translateY(6px) scale(0.97)}
#cc-pet-toast .pt-dot{
  width:7px;height:7px;border-radius:50%;background:var(--me-strong);flex:none;
  box-shadow:0 0 0 3px color-mix(in srgb,var(--me-strong) 20%,transparent);
}
#cc-pet-toast .pt-msg{flex:1;min-width:0;color:var(--lg-text)}
#cc-pet-toast .pt-msg strong{color:var(--me-strong);font-weight:700;white-space:nowrap}
#cc-pet-toast .pt-undo{
  flex:none;appearance:none;border:1px solid color-mix(in srgb,var(--me-strong) 25%,transparent);cursor:pointer;
  font:700 12.5px/1 system-ui,sans-serif;padding:7px 14px;border-radius:999px;
  background:color-mix(in srgb,var(--me) 80%,transparent);color:var(--me-strong);
  box-shadow:inset 0 1px 0 rgb(255 255 255 / 0.55);
  transition:filter .15s,transform .12s;
}
#cc-pet-toast .pt-undo:hover{filter:brightness(0.96)}
#cc-pet-toast .pt-undo:active{transform:scale(0.95)}
#cc-pet-toast .pt-bar{
  position:absolute;left:0;right:0;bottom:0;height:2.5px;
  background:linear-gradient(90deg,var(--me-strong),color-mix(in srgb,var(--me-strong) 45%,transparent));
  transform-origin:left center;
}

@keyframes ccPetIn{from{opacity:0;transform:translateY(4px) scale(.94)}}
@keyframes ccPetAppear{from{opacity:0;transform:translateY(10px) scale(.92)}}
@keyframes ccPcOpen{from{opacity:0;transform:translateY(6px) scale(.94)}}
@keyframes ccPetPulse{50%{box-shadow:0 0 0 4px var(--me)}}
@keyframes ccPetWork{50%{transform:translateY(-4px) rotate(2deg)}}

@media (max-width:600px){
  #cc-pet:not(.mini) .pet-dock{opacity:1;visibility:visible;transform:none;pointer-events:auto}
  #cc-pet:not(.mini) .pet-work{bottom:35px}
  #cc-pet-console{
    width:min(328px,calc(100vw - 24px));max-height:calc(100dvh - 24px);overflow-y:auto;
    border-radius:24px;padding:14px 14px 12px;
  }
  #cc-pet-toast{left:12px;right:12px;max-width:none;bottom:14px}
}
@media(prefers-reduced-motion:reduce){
  #cc-pet *,#cc-pet,#cc-pet-console *,#cc-pet-console,#cc-pet-toast{animation:none!important;transition:none!important}
}
`;

export async function mount(api, host, state, signal) {
  const { watch } = Vue;
  const {
    tabs, sessions, select, openSid, active, current,
    appearance, setAppearance, theme, themes, modelAura,
  } = host || {};

  const on = (node, event, fn, opts = {}) => node?.addEventListener(event, fn, { ...opts, signal });
  const stop = fn => on(signal, 'abort', fn, { once: true });
  const observe = (...args) => stop(watch(...args));

  const key = 'cc.mascot.v1.';
  const read = (name, alt) => { try { return JSON.parse(localStorage.getItem(key + name)) ?? alt; } catch { return alt; } };
  const save = (name, value) => { try { localStorage.setItem(key + name, JSON.stringify(value)); } catch {} };

  state.available = true;
  state.enabled = read('on', true) !== false;
  let mini = read('mini', false) === true;
  let saved = read('xy', null);
  if (!Number.isFinite(saved?.x) || !Number.isFinite(saved?.y)) saved = null;

  await api.loadLibs();
  if (signal.aborted) return;
  const model = await PIXI.live2d.Live2DModel.from(api.MODEL, { autoUpdate: false, autoInteract: false });
  if (signal.aborted) { model.destroy(); return; }

  const stage = new PIXI.Container();
  const ticker = new PIXI.Ticker();
  stage.addChild(model);

  let styleEl = document.getElementById('cc-pet-style');
  if (!styleEl) {
    styleEl = document.createElement('style');
    styleEl.id = 'cc-pet-style';
    styleEl.textContent = PET_CSS;
    document.head.append(styleEl);
  }

  const root = document.createElement('aside');
  root.id = 'cc-pet';
  root.setAttribute('aria-label', '桌面宠物看板娘');

  const themeMap = themes && Object.keys(themes).length ? themes : DEFAULT_THEMES;
  const swatchBtns = Object.entries(themeMap).map(([k, label]) =>
    `<button type="button" class="pc-sw" data-sw="${k}" title="主题色：${label}色" aria-label="主题色 ${label}色" aria-pressed="false"><i>${SVG.check}</i></button>`
  ).join('');

  root.innerHTML = `
    <button class="pet-face" type="button" aria-label="逗逗我，长按可拖动"><canvas></canvas></button>
    <span class="pet-work" hidden><i></i><span></span></span>
    <div class="pet-dock" role="toolbar" aria-label="桌宠快捷入口">
      <button type="button" class="pet-dock-ctl" title="打开随身快捷控制台" aria-label="随身快捷控制台" aria-expanded="false">${SVG.sliders}<span>控制</span></button>
      <span class="pet-dock-sep" aria-hidden="true"></span>
      <button type="button" class="pet-dock-min" title="最小化收起" aria-label="最小化收起">${SVG.minus}</button>
    </div>
    <button class="pet-note" aria-live="polite" type="button" hidden></button>
  `;

  const panel = document.createElement('section');
  panel.id = 'cc-pet-console';
  panel.className = 'pet-console';
  panel.setAttribute('role', 'dialog');
  panel.setAttribute('aria-label', '桌宠快捷控制台');
  panel.hidden = true;
  panel.innerHTML = `
    <header class="pc-head">
      <span class="pc-title"><i class="pc-dot" aria-hidden="true"></i>快捷控制</span>
      <button type="button" class="pc-x" title="收起控制台" aria-label="收起控制台">${SVG.close}</button>
    </header>
    <div class="pc-sec" data-pc-appearance>
      <div class="pc-sec-hd"><span>外观</span><span class="pc-sec-val" data-pc-app-val>自动</span></div>
      <div class="pc-seg" role="group" aria-label="明暗模式">
        <button type="button" data-app="system" aria-pressed="false">${SVG.auto}<span>自动</span></button>
        <button type="button" data-app="light" aria-pressed="false">${SVG.sun}<span>浅色</span></button>
        <button type="button" data-app="dark" aria-pressed="false">${SVG.moon}<span>深色</span></button>
      </div>
    </div>
    <div class="pc-sec" data-pc-theme>
      <div class="pc-sec-hd"><span>主题色</span><span class="pc-sec-val" data-pc-theme-val>绿色</span></div>
      <div class="pc-swatches" role="group" aria-label="主题色">${swatchBtns}</div>
    </div>
    <div class="pc-switches" data-pc-switches>
      <label class="pc-sw-row" data-pc-aura>
        <span class="pc-sw-lbl">${SVG.aura}<span>模型流光与氛围</span></span>
        <input type="checkbox" data-pc-aura-in><span class="pc-toggle" aria-hidden="true"></span>
      </label>
      <label class="pc-sw-row" data-pc-persona>
        <span class="pc-sw-lbl">${SVG.persona}<span>二次元风格界面</span></span>
        <input type="checkbox" data-pc-persona-in><span class="pc-toggle" aria-hidden="true"></span>
      </label>
    </div>
    <footer class="pc-foot">
      <button type="button" class="pc-act-min" data-pc-min title="最小化收起">${SVG.shrink}<span>收起</span></button>
      <button type="button" class="pc-act-rst" data-pc-rst title="重置回右下角">${SVG.reset}<span>归位</span></button>
      <button type="button" class="pc-act-off" data-pc-off title="关闭桌面宠物">${SVG.power}<span>关闭桌宠</span></button>
    </footer>
  `;

  const $ = s => root.querySelector(s);
  const $p = s => panel.querySelector(s);
  const face = $('.pet-face');
  const canvas = $('canvas');
  const ctx = canvas.getContext('2d');
  const dock = $('.pet-dock');
  const ctlBtn = $('.pet-dock-ctl');
  const minBtn = $('.pet-dock-min');
  const note = $('.pet-note');
  const badge = $('.pet-work');
  const closeBtn = $p('.pc-x');
  const appSec = $p('[data-pc-appearance]');
  const appVal = $p('[data-pc-app-val]');
  const appBtns = [...panel.querySelectorAll('[data-app]')];
  const themeSec = $p('[data-pc-theme]');
  const themeVal = $p('[data-pc-theme-val]');
  const swBtns = [...panel.querySelectorAll('[data-sw]')];
  const swBox = $p('[data-pc-switches]');
  const auraRow = $p('[data-pc-aura]');
  const auraIn = $p('[data-pc-aura-in]');
  const personaRow = $p('[data-pc-persona]');
  const personaIn = $p('[data-pc-persona-in]');
  const pcMinBtn = $p('[data-pc-min]');
  const pcRstBtn = $p('[data-pc-rst]');
  const pcOffBtn = $p('[data-pc-off]');

  const reduced = matchMedia('(prefers-reduced-motion: reduce)');
  const compact = matchMedia('(max-width: 600px)');
  const sysDark = matchMedia('(prefers-color-scheme: dark)');
  api.watchTheme();
  const filter = api.newRecolor();
  model.filters = [filter];
  api.applyRecolor(filter, api.themeRecolor.value);

  let timer = 0, fade = 0, raf = 0, hold = 0, toastTimer = 0, toastFade = 0, toastEl = null;
  let toastStart = 0, toastRemain = 0, toastHover = false;
  let x = 0, y = 0, size = 0, drag = null, point = null, last = 0, combo = 0, composer = null;
  let consoleOpen = false, wasHidden = true;

  function dismissToast(immediate = false) {
    clearTimeout(toastTimer); clearTimeout(toastFade);
    toastTimer = toastFade = 0; toastHover = false;
    if (!toastEl) return;
    const el = toastEl;
    if (immediate || reduced.matches) {
      toastEl = null; el.remove();
    } else {
      el.classList.add('leaving');
      toastFade = setTimeout(() => { if (toastEl === el) toastEl = null; el.remove(); }, 200);
    }
  }

  stop(() => {
    clearTimeout(timer); clearTimeout(fade); clearTimeout(hold); cancelAnimationFrame(raf);
    dismissToast(true);
    ticker.destroy(); stage.destroy({ children: true });
    root.remove(); panel.remove(); styleEl?.remove();
    state.ready = false; state.available = false; state.avoiding = false; state.done = null;
  });

  const clamp = (v, a, b) => Math.max(a, Math.min(v, b));
  const bounds = () => {
    const v = window.visualViewport, l = v?.offsetLeft || 0, t = v?.offsetTop || 0;
    return { l: l + 8, t: t + 8, r: l + (v?.width || innerWidth) - 10, b: t + (v?.height || innerHeight) - 10 };
  };
  const draw = () => api.drawTo(ctx, stage, size, size);

  const activeTab = () => current?.value ?? tabs?.value?.find?.(t => t.id === active?.value) ?? null;
  const personaOn = () => {
    if (typeof sessions?.feature === 'function') return !!sessions.feature('persona');
    return sessions?.globalSettings?.features?.persona !== false;
  };
  const isFreshAvoid = () => !!activeTab()?.fresh && personaOn();
  const isVisible = () => !!state.enabled && !isFreshAvoid();
  const live = () => isVisible() && !mini && !document.hidden && !reduced.matches;
  const isDarkMode = () => {
    const a = document.documentElement.dataset.appearance;
    return a ? a === 'dark' : sysDark.matches;
  };

  function refreshSwatches() {
    const pal = isDarkMode() ? THEME_PALETTE.dark : THEME_PALETTE.light;
    const cur = theme?.value || document.documentElement.dataset.theme || 'green';
    for (const btn of swBtns) {
      const k = btn.dataset.sw;
      const spec = pal[k] || pal.green;
      btn.style.setProperty('--sw', spec.strong);
      const isOn = cur === k;
      btn.classList.toggle('on', isOn);
      btn.setAttribute('aria-pressed', String(isOn));
    }
    const label = themeMap[cur] ? `${themeMap[cur]}色` : (pal[cur]?.name || cur);
    themeVal.textContent = label;
  }

  function syncConsoleUI() {
    // 1. 外观三段滑块（页面支持独立外观切换时自动展示）
    const hasApp = !!(appearance || typeof setAppearance === 'function' || window.ccAppearance);
    appSec.hidden = !hasApp;
    if (hasApp) {
      const mode = appearance?.value ?? window.ccAppearance?.mode ?? 'system';
      const labels = { system: '跟随系统', light: '浅色', dark: '深色' };
      appVal.textContent = labels[mode] || '跟随系统';
      for (const b of appBtns) {
        const isOn = b.dataset.app === mode;
        b.classList.toggle('on', isOn);
        b.setAttribute('aria-pressed', String(isOn));
      }
    }

    // 2. 6 主题色宝石玻璃珠
    const hasTheme = !!theme;
    themeSec.hidden = !hasTheme;
    if (hasTheme) refreshSwatches();

    // 3. 模型流光开关（存在时展示）与二次元风格界面开关
    const hasAura = !!modelAura;
    auraRow.hidden = !hasAura;
    if (hasAura) auraIn.checked = !!modelAura.value;

    const features = sessions?.globalSettings?.features;
    const hasPersona = !!(features && typeof sessions?.setFeature === 'function');
    personaRow.hidden = !hasPersona;
    if (hasPersona) {
      const busy = !!sessions.featureBusy?.value;
      personaIn.checked = features.persona !== false;
      personaIn.disabled = busy;
      personaRow.classList.toggle('busy', busy);
    }
    swBox.hidden = auraRow.hidden && personaRow.hidden;
  }

  function rectsOverlap(a, b, pad = 0) {
    return a.left < b.right + pad && a.right > b.left - pad && a.top < b.bottom + pad && a.bottom > b.top - pad;
  }

  function placeConsole() {
    if (!consoleOpen || panel.hidden) return;
    const v = bounds();
    const cw = panel.offsetWidth || 266;
    const ch = panel.offsetHeight || 280;
    const c = composer?.getBoundingClientRect();

    if (compact.matches) {
      const vw = v.r - v.l;
      const left = clamp(v.l + (vw - cw) / 2, v.l, v.r - cw);
      let top = v.b - ch - 4;
      if (c && c.width && top + ch > c.top - 8 && c.top - ch - 10 >= v.t) {
        top = c.top - ch - 10;
      }
      top = clamp(top, v.t, Math.max(v.t, v.b - ch));
      panel.style.left = `${Math.round(left)}px`;
      panel.style.top = `${Math.round(top)}px`;
      panel.style.setProperty('--pc-ox', '50%');
      panel.style.setProperty('--pc-oy', '100%');
      return;
    }

    const petRect = { left: x, top: y, right: x + size, bottom: y + size };
    const rightHalf = (x + size / 2) > (v.l + v.r) / 2;
    const gap = 10;

    const alignedX = rightHalf ? (x + size - cw) : x;
    const inwardX = rightHalf ? (x - cw - gap) : (x + size + gap);
    const outwardX = rightHalf ? (x + size + gap) : (x - cw - gap);
    const sideY = clamp(y + size - ch, v.t, Math.max(v.t, v.b - ch));

    const candidates = [
      { l: clamp(alignedX, v.l, v.r - cw), t: y - ch - gap, ox: rightHalf ? '92%' : '8%', oy: '100%' },
      { l: inwardX, t: sideY, ox: rightHalf ? '100%' : '0%', oy: '82%' },
      { l: clamp(alignedX, v.l, v.r - cw), t: y + size + gap, ox: rightHalf ? '92%' : '8%', oy: '0%' },
      { l: outwardX, t: sideY, ox: rightHalf ? '0%' : '100%', oy: '82%' },
    ];

    const score = cand => {
      const r = { left: cand.l, top: cand.t, right: cand.l + cw, bottom: cand.t + ch };
      let penalty = 0;
      if (r.left < v.l) penalty += (v.l - r.left) * 10;
      if (r.right > v.r) penalty += (r.right - v.r) * 10;
      if (r.top < v.t) penalty += (v.t - r.top) * 10;
      if (r.bottom > v.b) penalty += (r.bottom - v.b) * 10;
      if (c && c.width && rectsOverlap(r, c, 6)) penalty += 5000;
      if (rectsOverlap(r, petRect, 2)) penalty += 3000;
      return penalty;
    };

    let best = candidates[0], bestScore = Infinity;
    for (const cand of candidates) {
      const s = score(cand);
      if (s < bestScore) { bestScore = s; best = cand; if (s === 0) break; }
    }

    let finalL = clamp(best.l, v.l, Math.max(v.l, v.r - cw));
    let finalT = clamp(best.t, v.t, Math.max(v.t, v.b - ch));

    if (c && c.width) {
      const r = { left: finalL, top: finalT, right: finalL + cw, bottom: finalT + ch };
      if (rectsOverlap(r, c, 6) && c.top - ch - 10 >= v.t) {
        finalT = c.top - ch - 10;
      }
    }

    panel.style.left = `${Math.round(finalL)}px`;
    panel.style.top = `${Math.round(finalT)}px`;
    panel.style.setProperty('--pc-ox', best.ox);
    panel.style.setProperty('--pc-oy', best.oy);
  }

  function openConsole() {
    if (!isVisible() || mini) return;
    syncConsoleUI();
    consoleOpen = true;
    panel.hidden = false;
    root.classList.add('console-open');
    ctlBtn.setAttribute('aria-expanded', 'true');
    if (shown && !shown.sid) next();
    placeConsole();
  }

  function closeConsole() {
    if (!consoleOpen) return;
    consoleOpen = false;
    panel.hidden = true;
    root.classList.remove('console-open');
    ctlBtn.setAttribute('aria-expanded', 'false');
  }

  function toggleConsole() {
    if (consoleOpen) closeConsole(); else openConsole();
  }

  function positionToast(el) {
    const c = document.querySelector('main.log:not(.off) .composer')?.getBoundingClientRect();
    let bottom = compact.matches ? 14 : 20;
    if (c && c.width) {
      const vh = window.visualViewport?.height || innerHeight;
      const elRect = el.getBoundingClientRect();
      const rightEdge = innerWidth - (compact.matches ? 12 : 18);
      const leftEdge = rightEdge - elRect.width;
      const topEdge = vh - bottom - elRect.height;
      if (leftEdge < c.right + 8 && rightEdge > c.left - 8 && topEdge < c.bottom + 8 && vh - bottom > c.top - 8) {
        bottom = Math.max(bottom, Math.round(vh - c.top + 12));
      }
    }
    el.style.bottom = `${bottom}px`;
  }

  function showUndoToast() {
    dismissToast(true);
    const el = document.createElement('div');
    el.id = 'cc-pet-toast';
    el.setAttribute('role', 'status');
    el.setAttribute('aria-live', 'polite');
    el.innerHTML = `
      <i class="pt-dot" aria-hidden="true"></i>
      <span class="pt-msg">已关闭桌面宠物 · 随时可在「<strong>设置 → 桌面宠物看板娘</strong>」重新开启</span>
      <button type="button" class="pt-undo" data-pet-undo>撤销</button>
      <span class="pt-bar" aria-hidden="true"></span>
    `;
    toastEl = el;
    document.body.append(el);
    positionToast(el);

    const bar = el.querySelector('.pt-bar');
    const undoBtn = el.querySelector('.pt-undo');
    const DURATION = 5000;
    toastRemain = DURATION;

    const runToast = () => {
      if (!toastEl || toastEl !== el || toastHover) return;
      toastStart = performance.now();
      if (!reduced.matches && bar) {
        bar.style.transition = `transform ${Math.max(0, toastRemain)}ms linear`;
        bar.getBoundingClientRect();
        bar.style.transform = 'scaleX(0)';
      }
      toastTimer = setTimeout(() => dismissToast(false), Math.max(0, toastRemain));
    };

    const pauseToast = () => {
      if (!toastTimer) return;
      clearTimeout(toastTimer); toastTimer = 0;
      toastRemain = Math.max(0, toastRemain - (performance.now() - toastStart));
      if (bar) {
        bar.style.transition = 'none';
        bar.style.transform = `scaleX(${toastRemain / DURATION})`;
      }
    };

    el.addEventListener('pointerenter', () => { toastHover = true; pauseToast(); }, { signal });
    el.addEventListener('pointerleave', () => { toastHover = false; runToast(); }, { signal });
    undoBtn.addEventListener('click', () => {
      dismissToast(true);
      state.enabled = true;
    }, { signal });

    runToast();
  }

  const motion = happy => {
    if (reduced.matches || document.hidden || mini || !isVisible()) return;
    const defs = model.internalModel?.motionManager?.definitions || model.internalModel?.settings?.motions || {};
    const names = Object.keys(defs).filter(k => defs[k]?.length && !/^idle/i.test(k));
    const want = happy ? ['cheer', 'tapbody', 'happy', 'touch'] : ['touch', 'tapbody', 'shy', 'tap'];
    const group = want.map(s => names.find(k => k.toLowerCase() === s)).find(Boolean) || names[0];
    if (group) Promise.resolve(model.motion(group, Math.floor(Math.random() * defs[group].length), PIXI.live2d.MotionPriority.FORCE)).catch(() => {});
    face.getAnimations().forEach(a => a.cancel());
    face.animate(
      ['none', 'translateY(3px) scale(1.08,.88)', `translateY(-${happy ? 18 : 12}px) rotate(-6deg) scale(.93,1.09)`, 'rotate(4deg) scale(1.05,.94)', 'translateY(-4px)', 'none'].map(transform => ({ transform })),
      { duration: 560, easing: 'ease-out' }
    );
  };

  function placeNote() {
    if (note.hidden) return;
    const { l, t, r, b } = bounds(), w = note.offsetWidth, h = note.offsetHeight;
    const center = x + size / 2, left = clamp(center - w / 2, l, r - w);
    const below = y - h - 14 < t;
    let top = below ? y + size + 10 : y - h - 10;
    const c = composer?.getBoundingClientRect();
    if (c && c.width && left < c.right && left + w > c.left && top + h > c.top && top < c.bottom) top = c.top - h - 10;
    note.style.left = `${left - x}px`;
    note.style.top = `${clamp(top, t, b - h) - y}px`;
    note.style.setProperty('--tip', clamp(center - left, 18, w - 18) + 'px');
    note.classList.toggle('below', below);
  }

  function move(a, b) {
    const v = bounds();
    x = clamp(a, v.l, v.r - size);
    y = clamp(b, v.t, v.b - size);
    root.style.left = x + 'px';
    root.style.top = y + 'px';
    const dw = dock.offsetWidth || 96;
    dock.style.left = clamp(x + (size - dw) / 2, v.l, v.r - dw) - x + 'px';
    placeNote();
    placeConsole();
  }

  const ro = new ResizeObserver(() => layout());
  stop(() => ro.disconnect());

  function layout() {
    if (signal.aborted) return;
    const v = bounds();
    const c = document.querySelector('main.log:not(.off) .composer');
    if (c !== composer) { ro.disconnect(); if (c) ro.observe(c); composer = c; }
    const box = c?.getBoundingClientRect();
    const n = Math.max(20, Math.floor(Math.min(mini ? 42 : compact.matches ? 102 : 164, v.r - v.l, v.b - v.t)));
    if (n !== size || canvas.width !== Math.round(n * devicePixelRatio)) {
      size = n;
      root.style.setProperty('--size', n + 'px');
      canvas.width = canvas.height = Math.round(n * devicePixelRatio);
      const im = model.internalModel, w = im?.width || im?.originalWidth || 800, h = im?.height || im?.originalHeight || 800;
      const s = (n - 6) / Math.max(w, h);
      model.scale.set(s);
      model.position.set((n - w * s) / 2, (n - h * s) / 2);
      draw();
    }
    const right = v.r - size - 8, bottom = v.b - size - (compact.matches ? 78 : 66);
    let a = saved?.x ?? right, b = saved?.y ?? bottom;
    if (box?.width && a + size > box.left - 6 && a < box.right + 6 && b + size > box.top - 10 && b < box.bottom + 6) {
      if (box.top - size - 12 >= v.t) b = box.top - size - 12;
      else if (box.left - size - 8 >= v.l) a = box.left - size - 8;
      else if (box.right + size + 8 <= v.r) a = box.right + 8;
      else if (box.bottom + size + 8 <= v.b) b = box.bottom + 8;
    }
    move(a, b);
    if (toastEl) positionToast(toastEl);
  }

  ticker.maxFPS = 30;
  ticker.add(() => {
    if (point && !drag) {
      const nx = point.x - x, ny = point.y - y;
      point = null;
      model.focus?.(nx, ny);
    }
    model.update(ticker.deltaMS);
    draw();
  });

  const queue = [];
  let shown = null, remaining = 0, start = 0, hover = false;

  function pause() {
    if (timer) { clearTimeout(timer); timer = 0; remaining -= performance.now() - start; }
  }
  function resume() {
    if (!shown || timer || fade || hover || document.hidden || !isVisible()) return;
    start = performance.now();
    timer = setTimeout(() => {
      timer = 0;
      note.classList.add('leaving');
      fade = setTimeout(next, reduced.matches ? 0 : 200);
    }, Math.max(0, remaining));
  }
  function next() {
    clearTimeout(timer); clearTimeout(fade); timer = fade = 0;
    shown = null; hover = false; note.hidden = true;
    present();
  }
  function present() {
    if (shown || !queue.length || document.hidden || !isVisible()) return;
    shown = queue.shift();
    note.replaceChildren();
    note.classList.remove('leaving');
    if (shown.sid) {
      const title = document.createElement('b');
      title.textContent = shown.title;
      note.append('✨『', title, '』的任务做好啦！');
      note.title = '切换到 ' + shown.title;
      remaining = 6000;
    } else {
      note.textContent = shown.text;
      note.title = '收起';
      remaining = 2200;
    }
    note.hidden = false;
    placeNote();
    motion(!!shown.sid);
    resume();
  }

  const sidOf = t => t.path?.split('/').pop()?.replace(/\.jsonl$/, '') || t.sid || t.id;
  function complete(sid, title) {
    if (!state.enabled || !sid) return;
    const entry = queue.find(q => q.sid === sid);
    const found = tabs?.value?.find?.(t => sidOf(t) === sid) || sessions?.recent?.value?.find?.(t => sidOf(t) === sid);
    const msg = { sid, title: String(found?.title || title || '会话').trim() || '会话' };
    if (entry) Object.assign(entry, msg); else queue.push(msg);
    if (shown && !shown.sid) next(); else present();
  }

  on(note, 'pointerenter', () => { hover = true; pause(); });
  on(note, 'pointerleave', () => { hover = false; resume(); });
  on(note, 'mousedown', e => e.preventDefault());
  on(note, 'click', () => {
    const sid = shown?.sid; next();
    if (!sid) return;
    const t = tabs?.value?.find?.(t => sidOf(t) === sid);
    if (t) select?.(t); else Promise.resolve(openSid?.(sid)).catch(() => {});
  });

  const sent = new Map(), events = new Set();
  const emit = (sid, title) => {
    const now = performance.now();
    if (now - (sent.get(sid) ?? -Infinity) < 4500) return;
    sent.set(sid, now);
    if (sent.size > 256) sent.delete(sent.keys().next().value);
    complete(sid, title);
  };
  state.done = ev => {
    if (!ev?.sid || ev.kind !== 'done' || events.has(ev.id)) return;
    events.add(ev.id);
    if (events.size > 200) events.delete(events.values().next().value);
    emit(ev.sid, ev.title);
  };

  if (tabs && sessions) {
    observe(() => {
      const rows = new Map();
      for (const [sid, status] of Object.entries(sessions.sideStates?.value || {})) rows.set(sid, { status });
      for (const t of (tabs.value || [])) {
        const busy = t.running || t.busy || ['running', 'busy'].includes(t.status);
        const bad = t.chatError || t.failed || t.missing || t.loadError || t.autoGo?.stop || t.status === 'error';
        rows.set(sidOf(t), { title: t.title, status: busy ? 'run' : bad || t.fresh ? 'skip' : 'idle', tool: t.phase?.kind === 'tool' });
      }
      return rows;
    }, (rows, prev) => {
      const run = r => ['run', 'running', 'busy'].includes(r?.status);
      let count = 0, tool = false;
      for (const [sid, row] of rows) {
        if (run(row)) {
          count++;
          tool ||= row.tool;
          if (!run(prev?.get(sid)) && prev?.has(sid)) sent.delete(sid);
        } else if (run(prev?.get(sid)) && ['idle', 'done', 'unread'].includes(row.status)) {
          emit(sid, row.title);
        }
      }
      badge.hidden = !count;
      badge.lastElementChild.textContent = tool ? '工具运行中' : '正在回复';
      root.classList.toggle('working', !!count);
      panel.classList.toggle('working', !!count);
    }, { immediate: true });
  }

  function refresh() {
    const avoiding = isFreshAvoid();
    const visible = isVisible();
    state.avoiding = avoiding;
    root.dataset.avoid = avoiding ? '1' : '0';

    if (!visible) {
      closeConsole();
      root.hidden = true;
      root.classList.remove('appearing');
      if (!state.enabled) { queue.length = 0; next(); }
      else pause();
    } else {
      dismissToast(true);
      const entering = wasHidden;
      root.hidden = false;
      if (entering && state.ready && !reduced.matches) {
        root.classList.remove('appearing');
        void root.offsetWidth;
        root.classList.add('appearing');
      }
    }
    wasHidden = !visible;

    root.classList.toggle('mini', mini);
    face.setAttribute('aria-label', mini ? '恢复桌面宠物' : '逗逗我，长按可拖动');

    if (live()) {
      ticker.start();
    } else {
      ticker.stop();
      point = null;
    }

    if (document.hidden || !visible) {
      pause();
    } else {
      layout();
      if (consoleOpen) { syncConsoleUI(); placeConsole(); }
      present();
      resume();
    }
  }

  function shrink(v) {
    if (v) closeConsole();
    mini = v;
    save('mini', v);
    refresh();
  }

  function poke() {
    if (mini) { shrink(false); return; }
    if (consoleOpen) { closeConsole(); return; }
    if (shown?.sid) { motion(false); return; }
    const now = performance.now();
    combo = now - last < 1100 ? combo + 1 : 0;
    last = now;
    queue.unshift({ text: ['呀！别突然戳我啦 >_<', '再戳就要炸毛啦！', '在认真盯着呢 ~'][combo % 3] });
    next();
  }

  const release = (e, cancel = false) => {
    if (!drag || drag.id !== e.pointerId) return;
    const d = drag; drag = null; clearTimeout(hold);
    root.classList.remove('dragging');
    if (!cancel && d.moved) { saved = { x, y }; save('xy', saved); }
    else if (!cancel && !d.held && !d.far) poke();
    layout();
  };

  on(face, 'pointerdown', e => {
    if (!e.isPrimary || e.button !== 0 || drag) return;
    e.preventDefault();
    face.setPointerCapture(e.pointerId);
    drag = { id: e.pointerId, a: e.clientX, b: e.clientY, x, y, touch: e.pointerType === 'touch' };
    hold = setTimeout(() => { if (drag) { drag.held = true; root.classList.add('dragging'); closeConsole(); } }, 200);
  });
  on(face, 'pointermove', e => {
    if (e.pointerId !== drag?.id) return;
    const dx = e.clientX - drag.a, dy = e.clientY - drag.b;
    drag.far ||= Math.hypot(dx, dy) > 5;
    if (!drag.far || (drag.touch && !drag.held)) return;
    drag.moved = true;
    closeConsole();
    root.classList.add('dragging');
    move(drag.x + dx, drag.y + dy);
  });
  on(face, 'pointerup', e => release(e));
  for (const k of ['pointercancel', 'lostpointercapture']) on(face, k, e => release(e, true));
  on(face, 'contextmenu', e => e.preventDefault());
  on(face, 'click', e => { if (!e.detail) poke(); });

  on(dock, 'mousedown', e => e.preventDefault());
  on(ctlBtn, 'click', () => toggleConsole());
  on(minBtn, 'click', () => shrink(true));
  on(closeBtn, 'click', () => closeConsole());

  for (const b of appBtns) {
    on(b, 'click', () => {
      const mode = b.dataset.app;
      if (typeof setAppearance === 'function') setAppearance(mode);
      else if (window.ccAppearance?.set) window.ccAppearance.set(mode);
      else if (appearance) appearance.value = mode;
      syncConsoleUI();
    });
  }

  for (const b of swBtns) {
    on(b, 'click', () => {
      const k = b.dataset.sw;
      if (theme) theme.value = k;
      else document.documentElement.dataset.theme = k;
      syncConsoleUI();
    });
    on(b, 'pointerenter', () => {
      const k = b.dataset.sw;
      themeVal.textContent = themeMap[k] ? `${themeMap[k]}色` : k;
    });
    on(b, 'pointerleave', () => refreshSwatches());
  }

  on(auraIn, 'change', () => {
    if (modelAura) modelAura.value = auraIn.checked;
  });

  on(personaIn, 'change', () => {
    if (!sessions?.setFeature) return;
    Promise.resolve(sessions.setFeature('persona', personaIn.checked)).finally(() => syncConsoleUI());
  });

  on(pcMinBtn, 'click', () => shrink(true));
  on(pcRstBtn, 'click', () => {
    saved = null;
    save('xy', null);
    layout();
    placeConsole();
  });
  on(pcOffBtn, 'click', () => {
    closeConsole();
    state.enabled = false;
    showUndoToast();
  });

  on(document, 'pointerdown', e => {
    if (!consoleOpen) return;
    if (panel.contains(e.target) || ctlBtn.contains(e.target)) return;
    closeConsole();
  }, { capture: true });
  on(window, 'keydown', e => {
    if (e.key === 'Escape' && consoleOpen) {
      e.preventDefault();
      e.stopPropagation();
      closeConsole();
      ctlBtn.focus();
    }
  }, { capture: true });

  on(window, 'pointermove', e => {
    if (!drag && live() && e.pointerType !== 'touch') point = { x: e.clientX, y: e.clientY };
  }, { passive: true, capture: true });

  const schedule = () => { cancelAnimationFrame(raf); raf = requestAnimationFrame(layout); };
  on(window, 'resize', schedule);
  on(window.visualViewport, 'resize', schedule);
  on(window.visualViewport, 'scroll', schedule);
  on(document, 'visibilitychange', refresh);
  on(reduced, 'change', refresh);
  on(compact, 'change', () => { layout(); placeConsole(); });
  on(sysDark, 'change', () => { if (consoleOpen) syncConsoleUI(); });
  if (window.ccAppearance?.scheme) {
    on(window.ccAppearance.scheme, 'preference', () => { if (consoleOpen) syncConsoleUI(); });
    on(window.ccAppearance.scheme, 'change', () => { if (consoleOpen) syncConsoleUI(); });
  }
  on(window, 'storage', e => {
    if (e.key === key + 'on') state.enabled = read('on', true) !== false;
  });

  const mo = new MutationObserver(() => { if (consoleOpen) syncConsoleUI(); });
  mo.observe(document.documentElement, { attributes: true, attributeFilter: ['data-appearance', 'data-theme'] });
  stop(() => mo.disconnect());

  if (active) observe(active, () => { schedule(); refresh(); }, { flush: 'post' });
  observe(() => [activeTab()?.id, activeTab()?.fresh, personaOn()], () => {
    refresh();
    if (consoleOpen) syncConsoleUI();
  }, { flush: 'post' });

  observe(() => state.enabled, v => {
    save('on', v);
    if (v) dismissToast(true);
    refresh();
  });

  if (appearance) observe(appearance, () => { if (consoleOpen) syncConsoleUI(); });
  if (theme) observe(theme, () => { if (consoleOpen) syncConsoleUI(); });
  if (modelAura) observe(modelAura, () => { if (consoleOpen) syncConsoleUI(); });
  if (sessions?.globalSettings) {
    observe(() => [sessions.globalSettings.features?.persona, sessions.featureBusy?.value], () => {
      if (consoleOpen) syncConsoleUI();
    });
  }

  observe(api.themeRecolor, p => { api.applyRecolor(filter, p); draw(); });

  model.update(0);
  document.body.append(root, panel);
  on(face, 'animationend', () => root.classList.remove('appearing'));
  refresh();
  state.ready = true;
}
