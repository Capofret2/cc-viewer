// 开源版不含「吃什么」（一小圈人分享吃过的东西：帖子、店铺、照片、评论）。这里只留其余代码要用的名字，一律按「没开」走：
// eatOn 永远是假，侧边栏入口、账号页开关、斜杠指令都不出现；组件只是占位，不会被打开。
const { reactive } = Vue;

export const EAT_CMDS = [];
export const eatOn = () => false;
export const eatNote = t => t;

export function useEat() {
  const ea = reactive({ open: false, add: false, post: '', place: '', cp: { open: false }, pick: { open: false }, deck: { pid: '' } });
  const no = () => {};
  return { ea, openEat: no, closeEat: no, closePick: no, closeCompose: no, closeAdd: no, closePost: no, closePlace: no, closeDeck: no, bindVoice: no };
}

export const EatPage = { emits: ['close'], template: '<div></div>' };
