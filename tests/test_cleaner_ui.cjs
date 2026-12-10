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

function openCleanerPlugin(opts = {}) {
  const elements = new Map()
  const docKeydown = []
  let focusedId = null

  function makeEl(id) {
    const classes = new Set(
      id === 'step-1' || id === 'tab-manual' ? ['active'] : []
    )
    const attrs = { 'data-step': id.startsWith('step-') ? id.slice(5) : undefined }
    const listeners = {}
    let html = ''
    return {
      id,
      style: {},
      textContent: '',
      value: id === 'max-depth' ? '20'
        : id === 'scan-concurrency' ? '3'
        : id === 'scan-pause-ms' ? '150'
        : id === 'exec-concurrency' ? '3'
        : id === 'exec-pause-ms' ? '500'
        : id === 'match-logic' ? 'any'
        : id === 'task-interval-minutes' ? '1440'
        : id === 'task-daily-time' ? '03:00'
        : id === 'task-schedule-type' ? 'interval'
        : id === 'task-preset-select' ? 'current'
        : id.endsWith('-unit') ? '1048576'
        : id.endsWith('-val') ? '0'
        : '',
      checked: id === 'rule-recursive' || id === 'task-enabled' || id === 'task-dry-run',
      disabled: false,
      get innerHTML() { return html },
      set innerHTML(v) { html = String(v); if (id.endsWith('-select')) this.value = '' },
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
      trigger(type, ev = {}) { (listeners[type] || []).forEach(fn => fn(ev)) },
      focus() { focusedId = id },
      querySelectorAll(selector) {
        if (id === 'preview-list-area' && selector === '.match-check') {
          if (this._checksHtml !== html) {
            this._checksHtml = html
            const checks = []
            for (const m of html.matchAll(/data-fid="([^"]+)"([^>]*)>/g)) {
              const fid = m[1]
              let checked = m[2].includes('checked')
              const cbs = []
              checks.push({
                getAttribute(k) { return k === 'data-fid' ? fid : null },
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

  const modeCards = ['keep_only', 'delete_matched'].map(mode => {
    const el = makeEl('mode-card-' + mode)
    el.setAttribute('data-mode', mode)
    if (mode === 'keep_only') el.classList.add('active')
    return el
  })
  const viewTabs = ['matched', 'kept', 'dirs', 'errors'].map(v => {
    const el = makeEl('view-tab-' + v)
    el.setAttribute('data-view', v)
    if (v === 'matched') el.classList.add('active')
    return el
  })
  const tabBtns = ['manual', 'tasks', 'history'].map(t => {
    const el = makeEl('tab-btn-' + t)
    el.setAttribute('data-tab', t)
    if (t === 'manual') el.classList.add('active')
    return el
  })
  const stepNavs = [1, 2, 3].map(n => {
    const el = makeEl('step-nav-' + n)
    el.setAttribute('data-step', String(n))
    if (n === 1) el.classList.add('active')
    return el
  })

  const apiCalls = []
  const toasts = []
  const templateStore = (opts.templates || []).slice()
  const taskStore = (opts.tasks || []).slice()
  const historyStore = (opts.history || []).slice()

  let initCb = null
  const msgListeners = []

  const sandbox = {
    TextDecoder,
    TextEncoder,
    AbortController,
    setTimeout,
    clearTimeout,
    setInterval: () => 1,
    clearInterval: () => {},
    window: {
      location: { origin: 'http://localhost' },
      innerWidth: 1024,
      addEventListener(type, fn) { if (type === 'message') msgListeners.push(fn) },
    },
    document: {
      getElementById: getEl,
      addEventListener(type, fn) { if (type === 'keydown') docKeydown.push(fn) },
      createElement() {
        let text = ''
        let html = ''
        return {
          value: '',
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
        if (selector === '.step-panel') return [1, 2, 3].map(n => getEl('step-' + n))
        if (selector === '.steps-bar .step') return stepNavs
        if (selector === '.tab-panel') return ['manual', 'tasks', 'history'].map(t => getEl('tab-' + t))
        if (selector === '.tab-btn') return tabBtns
        if (selector === '.mode-card') return modeCards
        if (selector === '#preview-view-tabs .view-tab') return viewTabs
        return []
      },
    },
    DriveCat: {
      onInit(cb) { initCb = cb },
      resize() {},
      toast(msg, type) { toasts.push({ msg, type }) },
      getContext() { return { plugin_id: 'test-cleaner' } },
      fetch(path, init) {
        return sandbox.fetch('http://localhost/api/plugins/test-cleaner' + path, init)
      },
      api(method, path, body) {
        apiCalls.push({ method, path, body })
        if (method === 'GET' && path === '/cleaner/drives') {
          return Promise.resolve({ drives: opts.drives || [{ id: 1, name: '我的115', drive_type: '115', is_active: true }] })
        }
        if (method === 'GET' && path.startsWith('/cleaner/files')) {
          return Promise.resolve({ files: opts.files || [{ id: 'd1', name: '动漫', is_dir: true, size: 0 }] })
        }
        if (method === 'GET' && path === '/cleaner/presets') {
          return Promise.resolve({ presets: opts.presets || [] })
        }
        if (method === 'GET' && path === '/cleaner/templates') {
          return Promise.resolve({ templates: templateStore.slice() })
        }
        if (method === 'POST' && path === '/cleaner/templates') {
          const i = templateStore.findIndex(t => t.name === body.name)
          if (i >= 0) templateStore.splice(i, 1)
          templateStore.push(JSON.parse(JSON.stringify(body)))
          return Promise.resolve({ ok: true })
        }
        if (method === 'DELETE' && path.startsWith('/cleaner/templates/')) {
          const name = decodeURIComponent(path.slice('/cleaner/templates/'.length))
          const i = templateStore.findIndex(t => t.name === name)
          if (i >= 0) templateStore.splice(i, 1)
          return Promise.resolve({ ok: true })
        }
        if (method === 'GET' && path === '/cleaner/tasks') {
          return Promise.resolve({ tasks: taskStore.slice() })
        }
        if (method === 'POST' && path === '/cleaner/tasks') {
          const saved = { ...body, id: body.id || 't1', running: false }
          const i = taskStore.findIndex(t => t.id === saved.id)
          if (i >= 0) taskStore.splice(i, 1)
          taskStore.push(saved)
          return Promise.resolve({ ok: true, task: saved })
        }
        if (method === 'POST' && path.endsWith('/run')) {
          return Promise.resolve({ ok: true, history: { matched_files: 2, deleted_files: 2, status: 'success' } })
        }
        if (method === 'GET' && path.startsWith('/cleaner/history')) {
          return Promise.resolve({ items: historyStore.slice(), total: historyStore.length })
        }
        return Promise.resolve({ ok: true })
      },
    },
    fetch(url, init) {
      const parsedBody = JSON.parse(init.body)
      apiCalls.push({ method: 'SSE', path: url, headers: init.headers, body: parsedBody })
      if (opts.force401) {
        return Promise.resolve({ ok: false, status: 401, text: () => Promise.resolve('{"detail":"expired"}') })
      }
      if (url.endsWith('/cleaner/scan-stream')) {
        return Promise.resolve(makeSseResponse(opts.scanEvents || [
          { type: 'scanning', scanned_dirs: 1, scanned_files: 3, matched_files: 2, matched_bytes: 3072, current_path: '/动漫' },
          {
            type: 'result',
            summary: { scanned_dirs: 2, scanned_files: 3, kept_files_count: 1, kept_bytes: 1_000_000_000, matched_files_count: 2, matched_bytes: 3072, empty_dirs_count: 1, elapsed_ms: 12 },
            matched_files: [
              { id: 'f_jpg', name: 'poster.jpg', path: '/动漫/poster.jpg', size: 2048, extension: 'jpg', reason: '非保留类型 (.jpg)' },
              { id: 'f_nfo', name: 'tv.nfo', path: '/动漫/tv.nfo', size: 1024, extension: 'nfo', reason: '非保留类型 (.nfo)' },
            ],
            kept_samples: [
              { id: 'f_mkv', name: 'ep01.mkv', path: '/动漫/ep01.mkv', size: 1_000_000_000, extension: 'mkv', reason: '符合保留条件' },
            ],
            empty_dirs: [
              { id: 'd_sub', name: '杂项', path: '/动漫/杂项', depth: 1, subtree_delete_file_ids: [], child_dir_ids: [] },
            ],
            extension_stats: { jpg: { count: 1, bytes: 2048 }, nfo: { count: 1, bytes: 1024 } },
            scan_errors: [],
            truncated: false,
          },
        ]))
      }
      if (url.endsWith('/cleaner/execute')) {
        return Promise.resolve(makeSseResponse(opts.execEvents || [
          { type: 'start', total: 2, file_total: 2, dir_total: 0 },
          { type: 'progress', kind: 'file', file_id: 'f_jpg', name: 'poster.jpg', path: '/动漫/poster.jpg', size: 2048, status: 'success' },
          { type: 'progress', kind: 'file', file_id: 'f_nfo', name: 'tv.nfo', path: '/动漫/tv.nfo', size: 1024, status: 'failed', error: 'timeout' },
          { type: 'done', total: 2, success: 1, failed: 1, skipped: 0, deleted_files: 1, deleted_dirs: 0, freed_bytes: 2048, elapsed_ms: 20, rate: 50 },
        ]))
      }
      return Promise.reject(new Error('Unexpected fetch: ' + url))
    },
  }

  const code = readFileSync(join(__dirname, '../plugins/file-cleaner/ui/app.js'), 'utf8')
  vm.runInNewContext(code, sandbox)

  // 发送 host.init token
  msgListeners.forEach(fn => fn({
    data: { protocol: 'drivecat.plugin.v1', type: 'host.init', payload: { token: 'jwt-123' } },
  }))

  return {
    App: sandbox.window.App,
    getEl,
    apiCalls,
    toasts,
    getFocusedId: () => focusedId,
    init(ctx) { initCb(ctx) },
    flush() { return new Promise(r => setTimeout(r, 15)) },
  }
}

test('html contains required element ids', () => {
  const html = readFileSync(join(__dirname, '../plugins/file-cleaner/ui/index.html'), 'utf8')
  for (const id of [
    'drive-select', 'file-list', 'root-warning', 'presets-bar',
    'keep-extensions', 'exempt-extensions-keep', 'min-keep-size-val',
    'preview-list-area', 'btn-execute', 'modal-overlay', 'task-modal-overlay',
  ]) {
    assert.ok(html.includes(`id="${id}"`), `Missing element id="${id}" in index.html`)
  }
})

test('contextmenu dir entry skips Step 1 and defaults to video_only preset', async () => {
  const ui = openCleanerPlugin()
  ui.init({
    plugin_id: 'test-cleaner',
    drive_id: 1,
    parent_id: '0',
    selected_file: { id: 'd1', name: '动漫', is_dir: true },
  })
  await ui.flush()

  assert.equal(ui.getEl('step-2').classList.contains('active'), true)
  assert.ok(ui.getEl('step2-scope').textContent.includes('/动漫'))
  assert.ok(ui.getEl('keep-extensions').value.includes('mkv'))
  assert.equal(ui.getEl('exempt-extensions-keep').value, '')
})

test('SSE scan preview, uncheck file, double-confirm modal, and partial failure retry', async () => {
  const ui = openCleanerPlugin()
  ui.init({
    plugin_id: 'test-cleaner',
    drive_id: 1,
    parent_id: '0',
    selected_file: { id: 'd1', name: '动漫', is_dir: true },
  })
  await ui.flush()

  ui.App.goStep(3)
  await ui.flush()

  // 扫描完成，默认勾选 2 个文件
  assert.equal(ui.getEl('stat-scanned').textContent, '3')
  assert.match(ui.getEl('stat-matched').textContent, /^2 \(/)
  assert.equal(ui.getEl('btn-execute').disabled, false)

  // 取消勾选 f_jpg -> 剩余 1 个文件
  const checkboxes = ui.getEl('preview-list-area').querySelectorAll('.match-check')
  assert.equal(checkboxes.length, 2)
  checkboxes[0].toggleCheck(false)
  assert.match(ui.getEl('stat-matched').textContent, /^1 \(/)

  // 触发二次确认弹窗（焦点必须落到 modal-content 而不是确认按钮）
  ui.App.confirmExecute()
  assert.equal(ui.getEl('modal-overlay').style.display, 'flex')
  assert.equal(ui.getFocusedId(), 'modal-content')

  // 确认执行清理 -> 验证经 DriveCat.fetch 调 SSE /cleaner/execute
  ui.App.confirmModal()
  await ui.flush()

  const execCall = ui.apiCalls.find(c => c.method === 'SSE' && c.path.endsWith('/cleaner/execute'))
  assert.ok(execCall)
  assert.equal(execCall.body.items.length, 1)
  assert.equal(execCall.body.items[0].id, 'f_nfo')

  // 失败 1 项时按钮变成重试模式
  assert.match(ui.getEl('btn-execute').textContent, /重试失败文件 \(1\)/)
  assert.equal(ui.getEl('btn-execute').disabled, false)
})

test('contextmenu multi-dir selection passes all selected directories to Step 2', async () => {
  const ui = openCleanerPlugin()
  ui.init({
    plugin_id: 'test-cleaner',
    drive_id: 1,
    parent_id: '0',
    selected_file: { id: 'd1', name: '动漫', is_dir: true },
    selected_files: [
      { id: 'd1', name: '动漫', is_dir: true },
      { id: 'd2', name: '电影', is_dir: true },
      { id: 'f1', name: 'ignored.txt', is_dir: false },
    ],
  })
  await ui.flush()

  assert.equal(ui.getEl('step-2').classList.contains('active'), true)
  const scope = ui.getEl('step2-scope').textContent
  assert.ok(scope.includes('/动漫'))
  assert.ok(scope.includes('/电影'))
})

test('SSE 401 surfaces re-login guidance toast', async () => {
  const ui = openCleanerPlugin({ force401: true })
  ui.init({
    plugin_id: 'test-cleaner',
    drive_id: 1,
    parent_id: '0',
    selected_file: { id: 'd1', name: '动漫', is_dir: true },
  })
  await ui.flush()

  ui.App.goStep(3)
  await ui.flush()
  assert.ok(ui.toasts.some(t => t.type === 'error' && t.msg.includes('登录已失效')))
})

test('template save, overwrite confirmation, and scheduled task save', async () => {
  const ui = openCleanerPlugin()
  ui.init({ plugin_id: 'test-cleaner', drive_id: 1, parent_id: '0', selected_file: null })
  await ui.flush()

  // 保存新模板
  ui.App.saveTemplate()
  ui.getEl('modal-input').value = '我的视频规则'
  ui.App.confirmModal()
  await ui.flush()

  const postTpl = ui.apiCalls.find(c => c.method === 'POST' && c.path === '/cleaner/templates')
  assert.ok(postTpl)
  assert.equal(postTpl.body.name, '我的视频规则')
  assert.equal(ui.getEl('btn-update-template').disabled, false)

  // 保存定时任务
  ui.App.openTaskModalFromWizard()
  ui.getEl('task-name').value = '每日清理任务'
  ui.App.saveTaskFromModal()
  await ui.flush()

  const postTask = ui.apiCalls.find(c => c.method === 'POST' && c.path === '/cleaner/tasks')
  assert.ok(postTask)
  assert.equal(postTask.body.name, '每日清理任务')
  assert.equal(ui.getEl('tab-tasks').classList.contains('active'), true)
})
