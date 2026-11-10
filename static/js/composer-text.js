// 输入框（textarea）连同缓存提示单独一个小组件：v-model 写 tab.draft 只让它自己重画。
// 以前写在根模板（index.html）里，每打一个字整页跟着重画一次；号多、页面大的实例上整页重画很慢，手机上打字要好一会儿才出字。
// 根模板不要再读 tab.draft、tab.composing、tab.typed：有没有字用 chat.js 的 hasText，指令卡片用 cmdMenu（都走 computed，值变了才重画整页）。
// 父模板写在它上面的事件（@input、@keydown、@paste）经 $attrs 挂到 textarea 上；elRef 拿到 textarea 本身（chat.js 的 composerInput）。
// 手机输入法组字时 v-model 不写回 tab.draft，tab.typed 记着输入框的实时内容（含还没上屏的字母），指令卡片组字时看它；
// 还没上屏的拼音字母不进 v-model（tab.draft 还是空的），缓存提示要另外认 composing，不然提示压在拼音上
export const ComposerText = {
  props: { tab: Object, note: Object, placeholder: String, elRef: Function },
  inheritAttrs: false,
  template: `<textarea :ref="elRef" v-model="tab.draft" v-bind="$attrs" rows="1" :class="{ 'cache-ph': note }" :placeholder="placeholder"
    @input="tab.typed = $event.target.value" @compositionstart="tab.typed = $event.target.value; tab.composing = true"
    @compositionend="tab.composing = false"></textarea><span v-if="note && !tab.draft && !tab.composing" class="cache-hint"
    aria-hidden="true">{{ note.pre }}<em>{{ note.cost }}</em>{{ note.why }}</span>`,
};
