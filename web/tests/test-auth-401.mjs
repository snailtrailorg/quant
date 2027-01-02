import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { isLoginExpired401 } from '../src/auth401.js'

// 正路径：三码正/反判定（401 登录态唯一判定）
assert.equal(isLoginExpired401(), true)
assert.equal(isLoginExpired401(undefined), true)
assert.equal(isLoginExpired401('UNKNOWN_CODE'), true)
assert.equal(isLoginExpired401('ACCOUNT_UNAVAILABLE'), true)
assert.equal(isLoginExpired401('AUTH_UNAVAILABLE'), false)
assert.equal(isLoginExpired401('CREDENTIAL_REPLAY'), false)

// 反向注入门：排除集删 AUTH_UNAVAILABLE / CREDENTIAL_REPLAY 或误排 ACCOUNT_UNAVAILABLE 必红
const src = readFileSync(new URL('../src/auth401.js', import.meta.url), 'utf8')
const m = src.match(/LOGIN_PRESERVED_401\s*=\s*new Set\(\[([^\]]*)\]\)/)
assert.ok(m, 'auth401.js 缺唯一排除集声明')
const codes = [...m[1].matchAll(/['"]([A-Z_]+)['"]/g)].map(x => x[1]).sort()
assert.deepEqual(codes, ['AUTH_UNAVAILABLE', 'CREDENTIAL_REPLAY'])
console.log('test-auth-401 OK')
