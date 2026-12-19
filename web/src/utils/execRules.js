/** 任务级执行规则 → 本地化摘要（仅展示用）。 */
export function formatExecutionRules(r, t) {
  if (!r || !r.volume_type) return '—'
  let size
  if (r.volume_type === 'SHARES') size = `${t('execRules.shares')} ${r.volume ?? ''}`.trim()
  else if (r.volume_type === 'PERCENT') size = `${t('execRules.percent')} ${r.volume_pct ?? ''}%`.trim()
  else size = t('execRules.allIn')
  const price = r.price_type === 'MARKET' ? t('execRules.market')
    : r.price_type === 'LIMIT' ? t('execRules.limit') : (r.price_type || '—')
  const validity = r.order_validity === 'GTC' ? t('execRules.gtc')
    : r.order_validity === 'DAY' ? t('execRules.day') : (r.order_validity || '—')
  return `${size} · ${price} · ${validity}`
}
