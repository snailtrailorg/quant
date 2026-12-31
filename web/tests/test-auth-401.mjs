import assert from 'node:assert/strict'
import { isLoginExpired401 } from '../src/auth401.js'

assert.equal(isLoginExpired401(), true)
assert.equal(isLoginExpired401(undefined), true)
assert.equal(isLoginExpired401('UNKNOWN_CODE'), true)
assert.equal(isLoginExpired401('ACCOUNT_UNAVAILABLE'), true)
assert.equal(isLoginExpired401('AUTH_UNAVAILABLE'), false)
console.log('test-auth-401 OK')
