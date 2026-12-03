/* 语言切换器统一实现：直接复用页面自身的 <link rel="alternate" hreflang>，
   不再逐页硬编码 option，避免 hreflang 与下拉目标漂移。
   页面只需保留 <select class="lang-switch"> 空壳（或旧选项），本脚本会按 hreflang 重建。 */
(function () {
  var ORDER = ['zh-CN', 'en', 'ja', 'ko', 'fr', 'ru', 'bo', 'yue', 'es', 'pt'];
  var LABEL = {
    'zh-CN': '简体中文',
    'en': 'English',
    'ja': '日本語',
    'ko': '한국어',
    'fr': 'Français',
    'ru': 'Русский',
    'bo': 'བོད་སྐད།',
    'yue': '粵語',
    'es': 'Español',
    'pt': 'Português'
  };
  var ALIAS = { 'zh': 'zh-CN', 'zh-cn': 'zh-CN', 'zh-hans': 'zh-CN', 'zh-hant': 'zh-CN' };

  function canon(l) {
    l = (l || '').replace(/^\s+|\s+$/g, '');
    return ALIAS[l.toLowerCase()] || l;
  }

  /* hreflang 写的是绝对 URL。这里统一转成「相对当前页的站内路径」：
     线上、本地预览、file:// 打开都能正确跳转，也不受将来换自定义域名影响。 */
  var SEG = '/mbti-test/';

  function sitePath(p) {
    var i = p.indexOf(SEG);
    if (i >= 0) return p.slice(i + SEG.length);
    return p.replace(/^\/+/, '');
  }

  function hrefFor(raw) {
    try {
      var u = new URL(raw, location.href);
      var cur = sitePath(decodeURIComponent(location.pathname));
      var depth = cur.split('/').length - 1;
      var up = depth ? new Array(depth + 1).join('../') : '';
      var t = sitePath(u.pathname);
      if (t === '') return depth ? up : './';
      return up + t;
    } catch (e) {
      return raw;
    }
  }

  function build(select) {
    var links = document.querySelectorAll('link[rel="alternate"][hreflang]');
    var map = {};
    for (var i = 0; i < links.length; i++) {
      var k = canon(links[i].getAttribute('hreflang'));
      if (!LABEL[k] || map[k]) continue;
      var h = links[i].getAttribute('href');
      if (h) map[k] = h;
    }
    var langs = [];
    for (var n = 0; n < ORDER.length; n++) {
      if (map[ORDER[n]]) langs.push(ORDER[n]);
    }
    /* 只有一种语言（无译文对等页）时不显示切换器，避免空下拉或死链 */
    if (langs.length < 2) {
      select.hidden = true;
      select.innerHTML = '';
      return;
    }

    var cur = canon(document.documentElement.getAttribute('lang') || '');
    if (!map[cur]) {
      /* 兜底：hreflang 缺失时按当前页面路径判断所属语言 */
      var path = location.pathname;
      for (var m = 0; m < langs.length; m++) {
        var d = langs[m] === 'zh-CN' ? '' : '/' + langs[m] + '/';
        if (d && path.indexOf(d) >= 0) { cur = langs[m]; break; }
      }
    }
    if (!map[cur]) cur = langs[0];

    select.innerHTML = '';
    for (var q = 0; q < langs.length; q++) {
      var k2 = langs[q];
      var o = document.createElement('option');
      o.value = hrefFor(map[k2]);
      o.textContent = LABEL[k2];
      if (k2 === cur) o.selected = true;
      select.appendChild(o);
    }
    if (!select.getAttribute('onchange')) {
      select.addEventListener('change', function () {
        if (this.value) location.href = this.value;
      });
    }
    select.hidden = false;
    select.setAttribute('data-lang-ready', '1');
  }

  function run() {
    var sels = document.querySelectorAll('select.lang-switch');
    for (var i = 0; i < sels.length; i++) build(sels[i]);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', run);
  } else {
    run();
  }
})();
