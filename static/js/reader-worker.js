// 每份预览文档使用一次性独立 Worker：不做自动语言检测、不输出 HTML、不加载外部语法包
importScripts('../vendor/highlight.min.js');
self.onmessage = ({ data: { language, text } }) => {
  try {
    if (!hljs.getLanguage(language)) throw Error();
    const result = hljs.highlight(text, { language, ignoreIllegals: true });
    if (result.errorRaised) throw Error();
    const runs = [];
    function visit(node, scope, depth) {
      if (depth > 32 || runs.length >= 12000) throw Error();
      if (typeof node === 'string') runs.push([scope, node]);
      else for (const child of node.children) visit(child, node.scope || scope, depth + 1);
    }
    visit(result._emitter.rootNode, '', 0);
    self.postMessage(runs);
  } catch { self.postMessage(null); }
};
