const assert = require('node:assert/strict')
const { readFileSync } = require('node:fs')
const { join } = require('node:path')
const { test } = require('node:test')
const vm = require('node:vm')

function makeSseResponse(events) {
  const chunks = events.map(ev => `data: ${JSON.stringify(ev)}\n\n`).concat(['data: [DONE]\n\n'])
  let idx = 0
  return {
    ok: true,
    status: 200,
    body: {
      getReader() {
        return {
          read() {
            if (idx >= chunks.length) return Promise.resolve({ done: true, value: undefined })
            const bytes = new TextEncoder().encode(chunks[idx++])
            return Promise.resolve({ done: false, value: bytes })
          },
        }
      },
    },
  }
}

function openReuploadPlugin(opts = {}) {
  const elements = new Map()
  let focusedId = null

  function makeEl(id) {
    const classes = new Set(id === 'tab-tasks' ? ['active'] : [])
    const attrs = {}
    const listeners = {}
    let html = ''
    return {
      id,
      style: {},
      hidden: false,
      textContent: '',
      value: id === 'exec-concurrency' ? '2'
        : id === 'exec-pause-ms' ? '300'
        : id === 'sched-mode' ? 'direct'
        : id === 'sched-type' ? 'daily'
        : id === 'sched-daily-time' ? '00:05'
        : id === 'sched-interval-minutes' ? '60'
        : id === 'sched-max-tasks' ? '0'
        : id === 'sched-concurrency' ? '2'
        : id === 'sched-pause-ms' ? '300'
        : '',
      checked: id.startsWith('sched-') && id !== 'sched-dry-run',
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
      addEventListener(type, fn) { (listeners[type] = listeners[type] || []).push(fn) },
      focus() { focusedId = id },
      querySelectorAll(selector) {
        if (id === 'task-list' && selector === '.task-check') {
          if (this._checksHtml !== html) {
            this._checksHtml = html
            const checks = []
            for (const m of html.matchAll(/data-key="([^"]+)"([^>]*)>/g)) {
              const key = m[1]
              let checked = m[2].includes('checked')
              const cbs = []
              checks.push({
                getAttribute(k) { return k === 'data-key' ? key : null },
                get checked() { return checked },
                set checked(v) { checked = v },
                addEventListener(type, fn) { if (type === 'change') cbs.push(fn) },
                toggleCheck(val) { checked = val; cbs.forEach(fn => fn()) },
              })
            }
            this._checks = checks
          }
          return this._checks
        }
        return []
      },
      appendChild() {},
    }
  }

  function getEl(id) {
    if (!elements.has(id)) elements.set(id, makeEl(id))
    return elements.get(id)
  }

  const kindBtns = ['all', 'upload', 'transfer'].map(k => {
    const el = makeEl('kind-pill-' + k)
    el.setAttribute('data-kind', k)
    if (k === 'all') el.classList.add('active')
    return el
  })
  const statusBtns = ['all', 'quota_pending', 'deferred'].map(s => {
    const el = makeEl('status-pill-' + s)
    el.setAttribute('data-status', s)
    if (s === 'all') el.classList.add('active')
    return el
  })
  const modeCards = ['direct', 'reset_pending'].map(m => {
    const el = makeEl('mode-card-' + m)
    el.setAttribute('data-mode', m)
    if (m === 'direct') el.classList.add('active')
    return el
  })
  const tabBtns = ['tasks', 'schedules', 'history'].map(t => {
    const el = makeEl('tab-btn-' + t)
    el.setAttribute('data-tab', t)
    if (t === 'tasks') el.classList.add('active')
    return el
  })

  const sampleItems = opts.items || [
    {
      key: 'upload:1', kind: 'upload', id: 1, status: 'quota_pending',
      filename: 'movie1.mkv', file_size: 2048, retry_count: 1,
      post_action: 'delete', local_path: '/watch/movie1.mkv', remote_path: '/up/movie1.mkv',
      target_drive_id: 1, target_drive_name: 'GDrive A', watch_rule_name: '电影规则',
    },
    {
      key: 'transfer:2', kind: 'transfer', id: 2, status: 'deferred',
      filename: 'anime1.mkv', file_size: 4096, retry_count: 0,
      source_drive_id: 4, source_drive_name: '115', source_path: '/src/anime1.mkv',
      target_drive_id: 1, target_drive_name: 'GDrive A', target_path: '/dst/anime1.mkv',
      sync_rule_name: '同步规则',
    },
  ]

  const sampleSummary = opts.summary || {
    total_count: sampleItems.length,
    total_bytes: 6144,
    upload_count: 1,
    transfer_count: 1,
    quota_pending_count: 1,
    deferred_count: 1,
    by_drive: [{ drive_id: 1, drive_name: 'GDrive A', count: 2, bytes: 6144 }],
  }

  const scheduleStore = (opts.schedules || []).slice()
  const historyStore = (opts.history || []).slice()
  const apiCalls = []
  const toasts = []
  const msgListeners = []
  let initCb = null
  let resizeCount = 0

  const sandbox = {
    TextDecoder,
    TextEncoder,
    AbortController,
    setTimeout,
    clearTimeout,
    window: {
      location: { origin: 'http://localhost' },
      addEventListener(type, fn) { if (type === 'message') msgListeners.push(fn) },
    },
    document: {
      documentElement: { style: {} },
      body: { style: {} },
      getElementById: getEl,
      createElement() {
        let text = ''
        let html = ''
        return {
          className: '',
          get textContent() { return text },
          set textContent(v) {
            text = String(v)
            html = text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')
          },
          get innerHTML() { return html },
          set innerHTML(v) { html = String(v) },
        }
      },
      querySelectorAll(selector) {
        if (selector === '#kind-filter-group .pill-btn') return kindBtns
        if (selector === '#status-filter-group .pill-btn') return statusBtns
        if (selector === '.mode-card') return modeCards
        if (selector === '.tab-btn') return tabBtns
        if (selector === '.tab-panel') return ['tasks', 'schedules', 'history'].map(t => getEl('tab-' + t))
        if (selector === '.sched-drive-check') return []
        return []
      },
    },
    DriveCat: {
      onInit(cb) { initCb = cb },
      resize() { resizeCount++ },
      toast(msg, type) { toasts.push({ msg, type }) },
      getContext() { return { plugin_id: 'test-reupload' } },
      fetch(path, init) {
        return sandbox.fetch('http://localhost/api/plugins/test-reupload' + path, init)
      },
      api(method, path, body) {
        apiCalls.push({ method, path, body })
        if (method === 'GET' && path === '/reupload/summary') {
          return Promise.resolve({
            summary: sampleSummary,
            preview_items: sampleItems.slice(0, 4),
            drives: [{ id: 1, name: 'GDrive A', drive_type: 'google', is_active: true }],
          })
        }
        if (method === 'GET' && path.startsWith('/reupload/tasks')) {
          return Promise.resolve({
            summary: sampleSummary,
            items: sampleItems,
            total: sampleItems.length,
            drives: [{ id: 1, name: 'GDrive A', drive_type: 'google', is_active: true }],
          })
        }
        if (method === 'POST' && path === '/reupload/preflight') {
          return Promise.resolve({
            mode: body.mode,
            summary: { total: 2, ready: 1, warning: 0, unready: 1, skip: 0, ready_bytes: 2048 },
            items: [
              { key: 'upload:1', kind: 'upload', id: 1, status: 'ready', reason: '就绪' },
              { key: 'transfer:2', kind: 'transfer', id: 2, status: 'unready', reason: '源文件不存在' },
            ],
          })
        }
        if (method === 'GET' && path === '/reupload/schedules') {
          return Promise.resolve({ schedules: scheduleStore.slice() })
        }
        if (method === 'POST' && path === '/reupload/schedules') {
          const saved = { ...body, id: body.id || 's1', running: false }
          scheduleStore.push(saved)
          return Promise.resolve({ ok: true, schedule: saved })
        }
        if (method === 'GET' && path.startsWith('/reupload/history')) {
          return Promise.resolve({ items: historyStore.slice(), total: historyStore.length })
        }
        return Promise.resolve({ ok: true })
      },
    },
    fetch(url, init) {
      const parsedBody = JSON.parse(init.body)
      apiCalls.push({ method: 'SSE', path: url, headers: init.headers, body: parsedBody })
      if (opts.force401) {
        return Promise.resolve({ ok: false, status: 401 })
      }
      if (url.endsWith('/reupload/execute')) {
        return Promise.resolve(makeSseResponse(opts.execEvents || [
          { type: 'start', run_id: 'r1', mode: parsedBody.mode, total: 2, total_bytes: 6144 },
          { type: 'task_start', key: 'upload:1', kind: 'upload', id: 1, filename: 'movie1.mkv', size: 2048 },
          { type: 'task_progress', key: 'upload:1', kind: 'upload', id: 1, filename: 'movie1.mkv', uploaded_bytes: 1024, total_bytes: 2048, percent: 50 },
          { type: 'task_done', key: 'upload:1', kind: 'upload', id: 1, filename: 'movie1.mkv', size: 2048, status: 'success', target_drive_name: 'GDrive A', post_action: { action: 'delete', applied: true, message: '已按规则删除本地源文件' } },
          { type: 'task_done', key: 'transfer:2', kind: 'transfer', id: 2, filename: 'anime1.mkv', size: 4096, status: 'failed', error: '网络超时' },
          { type: 'done', run_id: 'r1', mode: parsedBody.mode, total: 2, success: 1, failed: 1, skipped: 0, uploaded_bytes: 2048, post_action_deleted: 1, post_action_moved: 0, elapsed_ms: 42 },
        ]))
      }
      return Promise.reject(new Error('Unexpected fetch: ' + url))
    },
  }

  const code = readFileSync(join(__dirname, '../plugins/deferred-reupload/ui/app.js'), 'utf8')
  vm.runInNewContext(code, sandbox)

  msgListeners.forEach(fn => fn({
    data: { protocol: 'drivecat.plugin.v1', type: 'host.init', payload: { token: 'jwt-reupload' } },
  }))

  return {
    App: sandbox.window.App,
    getEl,
    apiCalls,
    toasts,
    getFocusedId: () => focusedId,
    getResizeCount: () => resizeCount,
    init(ctx) { initCb(ctx) },
    flush() { return new Promise(r => setTimeout(r, 20)) },
  }
}

test('html contains required element ids', () => {
  const html = readFileSync(join(__dirname, '../plugins/deferred-reupload/ui/index.html'), 'utf8')
  for (const id of [
    'widget-root', 'standalone-root', 'kpi-total', 'filter-drive',
    'task-list', 'btn-preflight', 'btn-execute', 'confirm-modal',
    'schedule-modal', 'history-list', 'w-btn-reupload',
  ]) {
    assert.ok(html.includes(`id="${id}"`), `Missing id="${id}"`)
  }
})

test('standalone preflight, select ready, confirm modal post_action warning, and SSE execute', async () => {
  const ui = openReuploadPlugin()
  ui.init({ plugin_id: 'test-reupload' })
  await ui.flush()

  assert.equal(ui.getEl('widget-root').hidden, true)
  assert.equal(ui.getEl('standalone-root').hidden, false)
  assert.equal(ui.getEl('kpi-total').textContent, '2')
  assert.equal(ui.getEl('btn-execute').disabled, false)

  // 运行预检
  await ui.App.runPreflight()
  await ui.flush()
  assert.equal(ui.getEl('preflight-summary').style.display, 'flex')
  assert.equal(ui.getEl('btn-select-ready').style.display, 'inline-flex')

  // 仅选预检通过 -> 剩 1 项 (upload:1, post_action=delete)
  ui.App.selectReadyOnly()
  assert.match(ui.getEl('btn-execute').textContent, /\(1\)/)

  // 打开二次确认弹窗 -> 验证聚焦与 post_action 提示
  ui.App.openExecuteConfirm()
  assert.equal(ui.getEl('confirm-modal').style.display, 'flex')
  assert.equal(ui.getFocusedId(), 'confirm-modal-content')
  assert.ok(ui.getEl('confirm-modal-body').innerHTML.includes('delete'))

  // 确认执行 -> 经 DriveCat.fetch 调 SSE /reupload/execute
  ui.App.confirmExecute()
  await ui.flush()
  const execCall = ui.apiCalls.find(c => c.method === 'SSE' && c.path.endsWith('/reupload/execute'))
  assert.ok(execCall)
  assert.equal(execCall.body.items.length, 1)
  assert.equal(execCall.body.mode, 'direct')
  assert.match(ui.getEl('btn-retry-failed').textContent, /重试失败项 \(1\)/)
})

test('SSE 401 shows re-login error toast', async () => {
  const ui = openReuploadPlugin({ force401: true })
  ui.init({ plugin_id: 'test-reupload' })
  await ui.flush()

  ui.App.openExecuteConfirm()
  ui.App.confirmExecute()
  await ui.flush()
  assert.ok(ui.toasts.some(t => t.type === 'error' && t.msg.includes('登录已失效')))
})

test('schedules creation and history tab loading', async () => {
  const ui = openReuploadPlugin({
    history: [{ id: 'h1', schedule_name: '测试历史', status: 'success', mode: 'direct', total: 2, success: 2, failed: 0, skipped: 0, uploaded_bytes: 2048, elapsed_ms: 10, ran_at: 1700000000 }],
  })
  ui.init({ plugin_id: 'test-reupload' })
  await ui.flush()

  ui.App.switchTab('schedules')
  await ui.flush()
  ui.App.openScheduleModal()
  ui.getEl('sched-name').value = '零点自动续传'
  await ui.App.saveSchedule()
  await ui.flush()

  const postSched = ui.apiCalls.find(c => c.method === 'POST' && c.path === '/reupload/schedules')
  assert.ok(postSched)
  assert.equal(postSched.body.name, '零点自动续传')

  ui.App.switchTab('history')
  await ui.flush()
  assert.ok(ui.getEl('history-list').innerHTML.includes('测试历史'))
})

test('dashboard widget mode renders stats, inline confirm, and one-click SSE reupload', async () => {
  const ui = openReuploadPlugin()
  ui.init({
    plugin_id: 'test-reupload',
    position: 'dashboard.widget',
    match: { card: 'deferred', size: 'medium' },
  })
  await ui.flush()

  assert.equal(ui.getEl('widget-root').hidden, false)
  assert.equal(ui.getEl('standalone-root').hidden, true)
  assert.equal(ui.getEl('app').classList.contains('widget-mode'), true)
  assert.equal(ui.getEl('w-stat-total').textContent, '2')
  assert.ok(ui.getResizeCount() > 0)

  ui.App.setWidgetMode('reset_pending')
  ui.App.requestWidgetReupload()
  assert.equal(ui.getEl('w-confirm-bar').style.display, 'flex')

  ui.App.executeWidgetReupload()
  await ui.flush()
  const execCall = ui.apiCalls.find(c => c.method === 'SSE' && c.path.endsWith('/reupload/execute'))
  assert.ok(execCall)
  assert.equal(execCall.body.all_deferred, true)
  assert.equal(execCall.body.trigger, 'widget')
  assert.equal(execCall.body.mode, 'reset_pending')
})
