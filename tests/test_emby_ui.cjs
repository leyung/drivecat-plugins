const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const vm = require('node:vm')

function openEmbyPlugin(opts = {}) {
  const elements = new Map()

  function makeEl(id) {
    const classes = new Set(id === 'tab-settings' ? ['active'] : [])
    const attrs = {}
    let html = ''
    return {
      id,
      style: {},
      textContent: '',
      value: id === 'cfg-api-prefix' ? '/emby'
        : id === 'cfg-auth-mode' ? 'header'
        : id === 'cfg-timeout-seconds' ? '15'
        : id === 'cfg-default-refresh-mode' ? 'path_updated'
        : id === 'cfg-update-type' ? 'Created'
        : id === 'cfg-quiet-seconds' ? '15'
        : id === 'cfg-max-wait-seconds' ? '120'
        : id === 'cfg-idle-scope' ? 'all'
        : id === 'cfg-post-idle-delay' ? '5'
        : id === 'map-path-style' ? 'auto'
        : id === 'map-refresh-mode' ? 'inherit'
        : id === 'map-dir-depth' ? '0'
        : id === 'map-notify-target' ? 'dir'
        : '',
      checked: id === 'cfg-verify-ssl' || id === 'cfg-media-filter-enabled' || id.startsWith('evt-') || id === 'map-enabled',
      disabled: false,
      get innerHTML() { return html },
      set innerHTML(v) { html = String(v) },
      classList: {
        toggle(name, enabled) {
          if (enabled === undefined) {
            if (classes.has(name)) classes.delete(name); else classes.add(name)
          } else if (enabled) classes.add(name); else classes.delete(name)
        },
        contains(name) { return classes.has(name) },
        add(name) { classes.add(name) },
        remove(name) { classes.delete(name) },
      },
      getAttribute(k) { return attrs[k] || null },
      setAttribute(k, v) { attrs[k] = String(v) },
      addEventListener() {},
    }
  }

  function getEl(id) {
    if (!elements.has(id)) elements.set(id, makeEl(id))
    return elements.get(id)
  }

  const tabBtns = ['settings', 'queue', 'history'].map(t => {
    const el = makeEl('tab-btn-' + t)
    el.setAttribute('data-tab', t)
    if (t === 'settings') el.classList.add('active')
    return el
  })

  const apiCalls = []
  const toasts = []
  let initCb = null
  const msgListeners = []

  const configData = opts.config || {
    enabled: false,
    server_url: 'http://192.168.1.10:8096',
    api_key_set: true,
    api_prefix: '/emby',
    auth_mode: 'header',
    verify_ssl: true,
    timeout_seconds: 15,
    default_refresh_mode: 'path_updated',
    update_type: 'Created',
    events: {
      after_upload: true,
      after_transfer: true,
      after_folder_transfer: true,
      after_sync: true,
    },
    media_filter_enabled: true,
    media_extensions: ['mp4', 'mkv', 'strm'],
    quiet_seconds: 15,
    max_wait_seconds: 120,
    wait_transfer_idle: false,
    idle_scope: 'all',
    post_idle_delay_seconds: 5,
    mappings: [],
  }

  const drivesData = opts.drives || [
    { id: 1, name: '我的115', drive_type: '115', is_active: true },
    { id: 2, name: '我的GD', drive_type: 'google', is_active: true },
  ]

  const librariesData = opts.libraries || [
    { id: '3', name: '剧集库', collection_type: 'tvshows', locations: ['/mnt/115/剧集'] },
    { id: '4', name: '电影库', collection_type: 'movies', locations: ['Z:\\115\\电影'] },
  ]

  const statusStore = opts.status || {
    enabled: true,
    server_configured: true,
    paused: false,
    server_error: '',
    error: '',
    pending_count: 1,
    history_count: 25,
    bytes: 4096,
    stats: { skipped_non_media: 2, skipped_unmapped: 1 },
    idle: { waiting: false, active_total: 0, reason: '' },
    transfer_active: { total: 0, upload: 0, transfer: 0 },
    rows: [
      {
        id: 10,
        status: 'retry',
        cloud_path: '/影视/剧集/某剧',
        emby_path: '/mnt/115/剧集/某剧',
        drive_name: '我的115',
        refresh_mode: 'path_updated',
        file_count: 3,
        attempts: 1,
        due: 1700000100,
        error: 'HTTP 503',
      },
    ],
    history: Array.from({ length: 20 }, (_, i) => ({
      id: i + 1,
      status: 'success',
      cloud_path: `/影视/电影/M${i}`,
      emby_path: `/mnt/115/电影/M${i}`,
      drive_name: '我的115',
      actual_mode: 'path_updated',
      file_count: 1,
      http_status: 204,
      updated: 1700000000 + i,
      error: '',
    })),
  }

  const sandbox = {
    setTimeout,
    clearTimeout,
    window: {
      location: { origin: 'http://localhost' },
      addEventListener(type, fn) { if (type === 'message') msgListeners.push(fn) },
    },
    document: {
      getElementById: getEl,
      querySelectorAll(sel) {
        if (sel === '.tab-btn') return tabBtns
        if (sel === '.tab-panel') return ['settings', 'queue', 'history'].map(t => getEl('tab-' + t))
        return []
      },
      createElement() {
        let text = ''
        return {
          set textContent(v) { text = String(v) },
          get innerHTML() {
            return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
          },
        }
      },
    },
    DriveCat: {
      onInit(cb) { initCb = cb },
      getContext() { return { plugin_id: 'emby-refresh' } },
      fetch(path, init) {
        return sandbox.fetch('http://localhost/api/plugins/emby-refresh' + path, init)
      },
      toast(msg, type) { toasts.push({ msg, type }) },
      resize() {},
    },
    fetch(url, init) {
      const parsed = new URL(url)
      const path = parsed.pathname.replace(/^\/api\/plugins\/[^/]+/, '')
      const method = (init && init.method) || 'GET'
      const body = init && init.body ? JSON.parse(init.body) : undefined
      apiCalls.push({ method, path, query: parsed.search, body })
      if (opts.force401 && path !== '/emby-refresh/config') {
        return Promise.resolve({
          ok: false,
          status: 401,
          text() { return Promise.resolve('{"detail":"expired"}') },
        })
      }

      let respData = {}
      if (path === '/emby-refresh/config' && method === 'GET') {
        respData = { config: configData, drives: drivesData }
      } else if (path === '/emby-refresh/config' && method === 'POST') {
        Object.assign(configData, body, { api_key_set: true })
        delete configData.api_key
        respData = { ok: true, config: configData }
      } else if (path === '/emby-refresh/test-connection') {
        respData = { ok: true, info: { server_name: 'MyEmby', version: '4.8.10' }, http_status: 200 }
      } else if (path === '/emby-refresh/libraries') {
        respData = { ok: true, libraries: librariesData, http_status: 200 }
      } else if (path === '/emby-refresh/preview-mapping') {
        respData = {
          ok: true,
          media_ok: !String(body.filename || '').endsWith('.nfo'),
          matched: body.cloud_path === '/未映射' ? null : {
            rule_id: 'r1',
            rule_name: '剧集库',
            emby_path: '/mnt/115/剧集/某剧',
            refresh_mode: 'path_updated',
            library_id: '3',
            library_name: '剧集库',
          },
        }
      } else if (path === '/emby-refresh/test-refresh') {
        respData = { ok: true, actual_mode: 'path_updated', http_status: 204, message: 'OK' }
      } else if (path === '/emby-refresh/status') {
        const offset = Number(parsed.searchParams.get('offset') || 0)
        const historySlice = offset >= 20
          ? statusStore.history.slice(0, 5)
          : statusStore.history
        respData = { ...statusStore, history: historySlice }
      } else if (path.startsWith('/emby-refresh/retry/') || path.startsWith('/emby-refresh/cancel/')) {
        respData = { ok: true }
      } else if (path === '/emby-refresh/history/clear') {
        statusStore.history = []
        statusStore.history_count = 0
        respData = { ok: true }
      }

      return Promise.resolve({
        ok: true,
        status: 200,
        text() { return Promise.resolve(JSON.stringify(respData)) },
      })
    },
  }
  sandbox.window.DriveCat = sandbox.DriveCat

  const code = readFileSync(join(__dirname, '../plugins/emby-refresh/ui/app.js'), 'utf8')
  vm.runInNewContext(code, sandbox)
  for (const fn of msgListeners) {
    fn({ data: { protocol: 'drivecat.plugin.v1', type: 'host.init', payload: { token: 't1', context: { plugin_id: 'emby-refresh' } } } })
  }
  if (initCb) initCb({ plugin_id: 'emby-refresh' })

  return { sandbox, App: sandbox.window.App, getEl, apiCalls, toasts }
}

const tick = () => new Promise(r => setTimeout(r, 20))

test('html contains required element ids', () => {
  const html = readFileSync(join(__dirname, '../plugins/emby-refresh/ui/index.html'), 'utf8')
  for (const id of [
    'cfg-enabled', 'cfg-server-url', 'cfg-api-key', 'cfg-clear-api-key',
    'btn-test-conn', 'btn-fetch-libs', 'libraries-list',
    'mapping-list', 'mapping-editor', 'map-cloud-prefix', 'map-emby-prefix',
    'prev-cloud-path', 'btn-preview-mapping', 'preview-result',
    'cfg-wait-transfer-idle', 'cfg-idle-scope', 'cfg-post-idle-delay',
    'btn-save-config', 'btn-test-refresh', 'queue-list', 'history-list', 'confirm-modal',
  ]) {
    assert.ok(html.includes(`id="${id}"`), `Missing element id="${id}"`)
  }
})

test('init loads config, tests connection, fetches libraries, prefills mapping, previews & saves', async () => {
  const { App, getEl, apiCalls, toasts } = openEmbyPlugin()
  await tick()

  assert.equal(getEl('cfg-server-url').value, 'http://192.168.1.10:8096')
  assert.equal(getEl('api-key-status').textContent, '已保存')
  assert.ok(getEl('map-drive-id').innerHTML.includes('我的115'))

  App.testConnection()
  await tick()
  assert.ok(getEl('conn-feedback').textContent.includes('MyEmby v4.8.10'))

  App.fetchLibraries()
  await tick()
  assert.ok(getEl('libraries-list').innerHTML.includes('剧集库'))

  // 点击“添加为映射”预填媒体库信息
  App.addLibraryAsMapping(0)
  assert.equal(getEl('mapping-editor').style.display, 'flex')
  assert.equal(getEl('map-emby-prefix').value, '/mnt/115/剧集')
  assert.equal(getEl('map-library-id').value, '3')

  getEl('map-drive-id').value = '1'
  getEl('map-cloud-prefix').value = '/影视/剧集'
  App.saveMapping()
  assert.equal(getEl('mapping-editor').style.display, 'none')
  assert.ok(getEl('mapping-list').innerHTML.includes('/影视/剧集'))

  // 实时映射预览
  getEl('prev-drive-id').value = '1'
  getEl('prev-cloud-path').value = '/影视/剧集/某剧/S01'
  getEl('prev-filename').value = '01.mkv'
  App.previewMapping()
  await tick()
  assert.ok(getEl('preview-result').innerHTML.includes('/mnt/115/剧集/某剧'))

  // 保存全部配置
  getEl('cfg-enabled').checked = true
  getEl('cfg-wait-transfer-idle').checked = true
  getEl('cfg-post-idle-delay').value = '8'
  App.saveConfig()
  await tick()
  const saveCall = apiCalls.find(c => c.method === 'POST' && c.path === '/emby-refresh/config')
  assert.ok(saveCall)
  assert.equal(saveCall.body.enabled, true)
  assert.equal(saveCall.body.wait_transfer_idle, true)
  assert.equal(saveCall.body.post_idle_delay_seconds, 8)
  assert.equal(saveCall.body.mappings.length, 1)
  assert.ok(toasts.some(t => t.type === 'success'))
})

test('queue tab test refresh, retry/cancel, and history pagination/clear', async () => {
  const { App, getEl, apiCalls } = openEmbyPlugin()
  await tick()

  App.switchTab('queue')
  await tick()
  assert.equal(getEl('kpi-pending').textContent, '1')
  assert.ok(getEl('queue-list').innerHTML.includes('/mnt/115/剧集/某剧'))

  // 云端路径测试刷新
  getEl('test-drive-id').value = '1'
  getEl('test-cloud-path').value = '/影视/剧集/某剧'
  App.runTestRefresh()
  await tick()
  assert.ok(getEl('test-refresh-result').textContent.includes('刷新成功'))

  // 直接指定 Emby 目标测试刷新
  App.setTestMode('direct')
  getEl('test-emby-path').value = '/mnt/115/电影/某片'
  getEl('test-library-id').value = '4'
  App.runTestRefresh()
  await tick()
  const directCall = apiCalls.filter(c => c.path === '/emby-refresh/test-refresh').pop()
  assert.equal(directCall.body.emby_path, '/mnt/115/电影/某片')
  assert.equal(directCall.body.library_id, '4')

  App.retryBatch(10)
  App.cancelBatch(10)
  await tick()
  assert.ok(apiCalls.some(c => c.path === '/emby-refresh/retry/10'))
  assert.ok(apiCalls.some(c => c.path === '/emby-refresh/cancel/10'))

  // 历史分页与清空二次确认
  App.switchTab('history')
  await tick()
  assert.ok(getEl('history-page-info').textContent.includes('第 1 / 2 页'))
  App.nextHistoryPage()
  await tick()
  assert.ok(getEl('history-page-info').textContent.includes('第 2 / 2 页'))

  App.openClearConfirm()
  assert.equal(getEl('confirm-modal').style.display, 'flex')
  App.confirmClearHistory()
  await tick()
  assert.equal(getEl('confirm-modal').style.display, 'none')
  assert.ok(apiCalls.some(c => c.path === '/emby-refresh/history/clear'))
})

test('style.css preserves light defaults, dark theme contrast, select option and autofill overrides', () => {
  const css = readFileSync(join(__dirname, '../plugins/emby-refresh/ui/style.css'), 'utf8')
  const rootMatch = css.match(/:root\s*\{([^}]*)\}/)
  assert.ok(rootMatch, ':root block missing')
  const rootBody = rootMatch[1]
  assert.ok(rootBody.includes('--dc-bg-card: #ffffff'), ':root should default to light card background')
  assert.ok(rootBody.includes('--dc-text-primary: #1e293b'), ':root should default to dark primary text')
  assert.ok(rootBody.includes('color-scheme: light'), ':root should declare color-scheme: light')
  assert.ok(!rootBody.includes('--dc-bg-input'), ':root must not hardcode dark --dc-bg-input')

  const darkMatch = css.match(/\[data-theme="dark"\]\s*\{([^}]*)\}/)
  assert.ok(darkMatch, '[data-theme="dark"] block missing')
  assert.ok(darkMatch[1].includes('color-scheme: dark'), '[data-theme="dark"] should declare color-scheme: dark')
  assert.ok(darkMatch[1].includes('--dc-text-primary: #f1f1f4'), '[data-theme="dark"] should set light text fallback')

  assert.ok(css.includes('select option'), 'select option theme colors missing')
  assert.ok(css.includes(':-webkit-autofill'), 'autofill override missing')
  assert.ok(css.includes('-webkit-text-fill-color: var(--dc-text-primary)'), 'autofill text color override missing')
})

test('401 response reports expired login hint', async () => {
  const { App, getEl } = openEmbyPlugin({ force401: true })
  await tick()

  App.testConnection()
  await tick()
  assert.ok(getEl('conn-feedback').textContent.includes('登录已失效'))
})
