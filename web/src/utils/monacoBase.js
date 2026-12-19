/** Monaco 共享基础配置：字体族/字号取设计令牌（--font-code / --fs-code），避免各组件硬编码。 */
export function resolveCodeTypography() {
  let fontSize = 13
  try {
    const probe = document.createElement('span')
    probe.style.cssText = 'position:absolute;visibility:hidden;font-size:var(--fs-code)'
    document.body.appendChild(probe)
    const px = parseFloat(getComputedStyle(probe).fontSize)
    probe.remove()
    if (Number.isFinite(px) && px > 0) fontSize = px
  } catch { /* 回退 13 */ }
  const family = (getComputedStyle(document.documentElement).getPropertyValue('--font-code') || '').trim()
  return {
    fontSize: Math.round(fontSize * 100) / 100,
    fontFamily: family || 'ui-monospace, "SFMono-Regular", Consolas, monospace',
    lineHeight: Math.round(fontSize * 1.5),
  }
}

export function baseEditorOptions(overrides = {}) {
  return {
    theme: 'vs-dark',
    minimap: { enabled: false },
    scrollBeyondLastLine: false,
    automaticLayout: true,
    ...resolveCodeTypography(),
    ...overrides,
  }
}
