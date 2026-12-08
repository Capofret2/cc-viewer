// 选标签：新建会话里是一个下拉栏，「编辑标签」弹窗里直接摊开。点一下选上或取消，也能当场输入新标签；
// 每个标签带着自己的颜色，右键能换颜色
const { ref, computed, watch, onMounted, onUnmounted, inject } = Vue;
import { tagStyle } from './tag-color.js';

export const TagPicker = {
  props: {
    modelValue: { type: Array, default: () => [] },
    options: { type: Array, default: () => [] },   // 已有的全部标签
    inline: Boolean,                                // 直接摊开，不做成下拉
    loadState: { type: Object, default: null },
  },
  emits: ['update:modelValue', 'typing', 'load', 'retry'],   // typing：输入框里还没回车的字，弹窗保存时要一起算上
  setup(props, { emit }) {
    const open = ref(false);
    const typed = ref('');
    watch(typed, v => emit('typing', v), { flush: 'sync' });
    watch(open, on => on && emit('load'));
    onMounted(() => { if (props.inline) emit('load'); });
    // 已有的标签，再加上这次刚新建、列表里还没有的
    const all = computed(() => [...new Set([...props.options, ...props.modelValue])]);
    const has = t => props.modelValue.includes(t);
    const toggle = t => emit('update:modelValue',
      has(t) ? props.modelValue.filter(x => x !== t) : [...props.modelValue, t]);
    function add() {
      const t = typed.value.trim().slice(0, 24);
      typed.value = '';
      if (t && !has(t)) emit('update:modelValue', [...props.modelValue, t]);
    }
    // 下拉栏点别处就收起（面板自己吃掉点击）
    const shut = () => (open.value = false);
    onMounted(() => window.addEventListener('click', shut));
    onUnmounted(() => window.removeEventListener('click', shut));
    const colorMenu = inject('tagColorMenu', () => {});
    return { open, typed, all, has, toggle, add, tagStyle, colorMenu };
  },
  template: `
    <div class="tag-picker" :class="{ inline, open }">
      <button v-if="!inline" type="button" class="tag-trigger" @click.stop="open = !open">
        <span v-for="t in modelValue" :key="t" class="tag" :style="tagStyle(t)">{{ t }}</span>
        <span v-if="!modelValue.length" class="placeholder">不加标签</span>
        <svg viewBox="0 0 16 16"><path d="M4 6l4 4 4-4"/></svg>
      </button>
      <div v-if="inline || open" class="tag-panel" @click.stop>
        <transition name="tag-status">
          <div v-if="loadState && (loadState.loading || loadState.error || !loadState.loaded)" class="tag-load" role="status">
            <span>{{ loadState.loading ? (loadState.loaded ? '正在更新标签…' : '正在加载标签…')
              : loadState.error ? (loadState.loaded ? '标签未更新，显示上次结果' : '标签暂未加载') : '标签尚未加载' }}
              <small v-if="loadState.error && !loadState.loading">{{ loadState.error }}</small></span>
            <button v-if="loadState.error" type="button" :disabled="loadState.loading" @click="$emit('retry')">重试</button>
          </div>
        </transition>
        <!-- 一项一行，圆点一直在，选中的右边打勾（和侧边栏的漏斗、标签菜单一样） -->
        <div v-if="all.length" class="tag-opts">
          <button v-for="t in all" :key="t" type="button" class="tag-opt" :class="{ on: has(t) }" :style="tagStyle(t)"
                  @click="toggle(t)" @contextmenu.prevent="colorMenu($event, t)">
            <i class="menu-dot"></i><span class="tag-opt-name">{{ t }}</span><svg v-if="has(t)" viewBox="0 0 16 16"><path d="M3.5 8.5l3 3 6-7"/></svg>
          </button>
        </div>
        <p v-else-if="!loadState || (loadState.loaded && !loadState.error && !loadState.loading)" class="empty">还没有标签，在下面输入一个</p>
        <!-- 下拉栏点别处时把没回车的字加上（面板是浮着的，加了不挪动别的东西）；摊开时列表会变长、把正要点的圈挤走，所以不在失焦时加，由保存时算上 -->
        <div class="tag-new"><input v-model="typed" maxlength="24" placeholder="新建标签，回车添加" @keydown.enter.prevent="add" @blur="inline || add()"><slot></slot></div>
      </div>
    </div>`,
};
