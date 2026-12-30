import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableWebPush, isWebPushEnabled, setWebPushEnabled, syncWebPushSubscription } from './webPush.js'

// The browser's push manager and the server are stand-ins: nothing is registered or sent.
const KEY = 'AQID' // bytes 1, 2, 3
const bytes = (...values) => new Uint8Array(values).buffer
const subscription = key => ({
  options: { applicationServerKey: key },
  toJSON: () => ({ endpoint: 'https://push.example/1', keys: { p256dh: 'a', auth: 'b' } }),
  unsubscribe: vi.fn(async () => true),
})

let existing, subscribe, posted

beforeEach(() => {
  localStorage.clear()
  existing = null
  posted = 0
  subscribe = vi.fn(async options => subscription(options.applicationServerKey.buffer))
  const registration = { pushManager: { getSubscription: async () => existing, subscribe } }
  Object.defineProperty(navigator, 'serviceWorker', {
    configurable: true, value: { register: async () => registration, ready: Promise.resolve(registration) },
  })
  vi.stubGlobal('PushManager', class {})
  vi.stubGlobal('Notification', { permission: 'granted', requestPermission: vi.fn(async () => 'granted') })
  vi.stubGlobal('fetch', vi.fn(async (url, options = {}) => {
    if (options.method === 'POST') posted += 1
    return { ok: true, json: async () => ({ status: 'ok', public_key: KEY }) }
  }))
})

afterEach(() => vi.unstubAllGlobals())

describe('push subscription renewal', () => {
  it('subscribes again when the browser lost the subscription, without asking for permission', async () => {
    setWebPushEnabled(true)
    expect(await syncWebPushSubscription()).toBeTruthy()
    expect(subscribe).toHaveBeenCalledTimes(1)
    expect(posted).toBe(1)
    expect(isWebPushEnabled()).toBe(true)
    expect(Notification.requestPermission).not.toHaveBeenCalled()
  })

  it('replaces a subscription made with an earlier server key', async () => {
    setWebPushEnabled(true)
    existing = subscription(bytes(9, 9, 9))
    await syncWebPushSubscription()
    expect(existing.unsubscribe).toHaveBeenCalled()
    expect(subscribe).toHaveBeenCalledTimes(1)
  })

  it('registers a valid subscription again as it is', async () => {
    setWebPushEnabled(true)
    existing = subscription(bytes(1, 2, 3))
    expect(await syncWebPushSubscription()).toBe(existing)
    expect(subscribe).not.toHaveBeenCalled()
    expect(posted).toBe(1)
  })

  it('does nothing where push was never turned on or is no longer allowed', async () => {
    expect(await syncWebPushSubscription()).toBeNull()
    setWebPushEnabled(true)
    Notification.permission = 'denied'
    expect(await syncWebPushSubscription()).toBeNull()
    expect(subscribe).not.toHaveBeenCalled()
    expect(isWebPushEnabled()).toBe(false)
  })

  it('turning push on uses the same subscription rules', async () => {
    await enableWebPush()
    expect(subscribe).toHaveBeenCalledTimes(1)
    expect(posted).toBe(1)
    expect(isWebPushEnabled()).toBe(true)
  })
})
