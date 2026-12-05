// 批212：多语言显示名取值——固定顺序，禁用 JSON 对象键序（PG jsonb 会重排键，
// 重启后回退值会从 zh 漂到 en）。加语言=在此追加一行。
export const PICK_ORDER = ['zh', 'en', 'zh-tw']

export function pickLocalized(obj, locale, fallback = '') {
  if (obj && typeof obj === 'object') {
    const cur = obj[locale]
    if (typeof cur === 'string' && cur.trim()) return cur
    for (const k of PICK_ORDER) {
      const v = obj[k]
      if (typeof v === 'string' && v.trim()) return v
    }
  }
  return fallback
}
