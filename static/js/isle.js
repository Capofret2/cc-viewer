// 岛（用来拆开整页重画）：不产生 DOM 的壳，把模板里的一块包起来，这块读到的响应式值变了只重画这一块，不带着整页。
// 用法：<isle n="名字">…原来的模板…</isle>。插槽里的 _ctx 还是根组件，模板写法、字符串 ref、指令、事件都照旧，内容不用改。
// 原理：默认插槽在这个组件自己的渲染 effect 里运行，读到的值记在它头上；根组件重画时，稳定插槽、props 没变的子组件不更新。
// 写在 v-for 里面的岛是动态插槽，外层重画时跟着重画，只能隔开「它自己变、外层不变」的高频值（状态行每秒跳的秒数等）。
// 不能放在 <transition> 里面当它的子元素（transition 要单个子元素），也不能拆开一条 v-if / v-else 链；in-DOM 模板里不能放进 table、select。
const { renderSlot } = Vue;
export const Isle = {
  name: 'Isle',
  __isle: true,
  props: { n: String },
  setup(props, { slots }) { return () => renderSlot(slots, 'default'); },
};
