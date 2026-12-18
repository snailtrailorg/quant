/** Monaco 编辑器主题跟随应用亮/暗色（html.dark），避免不同组件各自硬编码导致黑白不一致。 */
export const currentMonacoTheme = () =>
  document.documentElement.classList.contains('dark') ? 'vs-dark' : 'vs'

let refCount = 0
let monacoRef = null
let observer = null

const applyTheme = () => {
  if (!monacoRef) return
  monacoRef.editor.setTheme(currentMonacoTheme())
}

export function bindMonacoTheme(monaco) {
  monacoRef = monaco
  if (refCount === 0) {
    applyTheme()
    observer = new MutationObserver(applyTheme)
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] })
  } else {
    applyTheme()
  }
  refCount += 1
  let released = false
  return () => {
    if (released) return
    released = true
    refCount -= 1
    if (refCount === 0) {
      observer?.disconnect()
      observer = null
      monacoRef = null
    }
  }
}
