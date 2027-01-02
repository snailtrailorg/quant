// 登录失效唯一判定（D35 P0-0 / P0-2）：零依赖纯 ESM 模块，axios/SSE 与 Node 测试共消费。
// 仅 AUTH_UNAVAILABLE（认证依赖瞬时不可用）与 CREDENTIAL_REPLAY（凭证重放）保留登录态；
// 未知/缺码默认 true（fail-closed 清登录态），ACCOUNT_UNAVAILABLE 清登录态。
const LOGIN_PRESERVED_401 = new Set(['AUTH_UNAVAILABLE', 'CREDENTIAL_REPLAY'])

export function isLoginExpired401(code) {
  return !LOGIN_PRESERVED_401.has(code)
}
