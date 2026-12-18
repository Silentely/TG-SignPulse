// 首帧前同步应用主题与语言：避免首屏闪黑/闪白（FOUC），并让
// 屏幕阅读器/搜索引擎在 JS 挂载前就拿到正确的页面语言。
;(function () {
  try {
    var savedTheme = localStorage.getItem('theme')
    var prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches
    var isDark = savedTheme === 'dark' || (!savedTheme && prefersDark)
    if (isDark) {
      document.documentElement.classList.add('dark')
    }
    var themeColor = document.querySelector('meta[name="theme-color"]')
    if (themeColor) {
      themeColor.setAttribute('content', isDark ? '#0F171A' : '#F3F5F5')
    }
  } catch (e) {
    /* localStorage 不可用时回退默认（浅色） */
  }
  try {
    var savedLocale = localStorage.getItem('tg-signer-locale')
    document.documentElement.lang = savedLocale === 'en' ? 'en-US' : 'zh-CN'
  } catch (e) {
    /* 保持默认 zh-CN */
  }
})()
