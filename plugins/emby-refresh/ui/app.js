/**
 * Emby 媒体库自动刷新插件 — 前端交互逻辑
 */
;(function () {
  'use strict'

  var API_BASE = window.location.origin
  var _token = ''

  window.addEventListener('message', function (e) {
    if (e.data && e.data.protocol === 'drivecat.plugin.v1' && e.data.type === 'host.init') {
      _token = (e.data.payload && e.data.payload.token) || ''
    }
  })

  var DEFAULT_EXTENSIONS = [
    'mp4', 'mkv', 'avi', 'mov', 'wmv', 'flv', 'webm', 'm4v',
    'ts', 'm2ts', 'mts', 'rmvb', 'rm', 'mpg', 'mpeg', 'vob',
    '3gp', 'iso', 'strm', 'srt', 'ass', 'ssa', 'sub', 'idx', 'sup', 'vtt',
  ]

  var state = {
    activeTab: 'settings',
    drives: [],
    libraries: [],
    mappings: [],
    editingMappingId: null,
    apiKeySet: false,
    testMode: 'cloud',
    historyOffset: 0,
    historyLimit: 20,
    historyTotal: 0,
  }

  // ── Init ──

  if (typeof DriveCat !== 'undefined' && DriveCat.onInit) {
    DriveCat.onInit(function () {
      loadConfig()
    })
  }

  function resizePanel() {
    if (typeof DriveCat !== 'undefined' && DriveCat.resize) {
      DriveCat.resize()
    }
  }

  // ── 通用工具 ──

  function esc(str) {
    var d = document.createElement('div')
    d.textContent = str == null ? '' : String(str)
    return d.innerHTML
  }

  function formatSize(bytes) {
    var n = Number(bytes || 0)
    if (!n || n <= 0) return '0 B'
    var units = ['B', 'KB', 'MB', 'GB', 'TB']
    var idx = 0
    while (n >= 1024 && idx < units.length - 1) {
      n /= 1024
      idx++
    }
    return (idx === 0 ? n : n.toFixed(2)) + ' ' + units[idx]
  }

  function formatTime(ts) {
    if (!ts) return '—'
    var d = new Date(Number(ts) * 1000)
    if (isNaN(d.getTime())) return '—'
    var pad = function (x) { return x < 10 ? '0' + x : String(x) }
    return (
      d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
      ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds())
    )
  }

  function modeLabel(mode) {
    if (mode === 'path_updated') return '精准路径通知'
    if (mode === 'library_refresh') return '媒体库刷新'
    if (mode === 'library_refresh_fallback') return '回退媒体库刷新'
    if (mode === 'path_with_fallback') return '路径通知 + 自动回退'
    if (mode === 'inherit') return '跟随全局'
    return mode || '—'
  }

  function statusBadge(status) {
    var map = {
      waiting: ['等待合并', 'badge-primary'],
      sending: ['发送中', 'badge-primary'],
      retry: ['等待重试', 'badge-warn'],
      exhausted: ['重试耗尽', 'badge-err'],
      failed: ['失败', 'badge-err'],
      auth: ['鉴权暂停', 'badge-err'],
      success: ['已刷新', 'badge-ok'],
      cancelled: ['已取消', 'badge-muted'],
    }
    var pair = map[status] || [status || '未知', 'badge-muted']
    return '<span class="badge ' + pair[1] + '">' + esc(pair[0]) + '</span>'
  }

  function showToast(msg, type) {
    if (typeof DriveCat !== 'undefined' && DriveCat.toast) {
      DriveCat.toast(msg, type || 'info')
    }
  }

  function setFeedback(elId, msg, isError) {
    var el = document.getElementById(elId)
    if (!el) return
    el.textContent = msg || ''
    el.className = 'inline-feedback' + (msg ? (isError ? ' err' : ' ok') : '')
  }

  function pluginId() {
    var ctx = (typeof DriveCat !== 'undefined' && DriveCat.getContext) ? DriveCat.getContext() : {}
    return (ctx && ctx.plugin_id) || ''
  }

  function apiFetch(method, path, body) {
    return fetch(API_BASE + '/api/plugins/' + pluginId() + path, {
      method: method,
      headers: {
        'Content-Type': 'application/json',
        Authorization: 'Bearer ' + _token,
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    }).then(function (resp) {
      return resp.text().then(function (text) {
        var parsed = null
        try {
          parsed = text ? JSON.parse(text) : {}
        } catch (e) {
          parsed = { detail: text }
        }
        if (!resp.ok) {
          var msg = (parsed && (parsed.detail || parsed.error || parsed.message)) || ('HTTP ' + resp.status)
          throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg))
        }
        return parsed
      })
    })
  }

  // ── 页签切换 ──

  function switchTab(tab) {
    state.activeTab = tab
    var btns = document.querySelectorAll('.tab-btn')
    for (var i = 0; i < btns.length; i++) {
      var b = btns[i]
      b.classList.toggle('active', b.getAttribute('data-tab') === tab)
    }
    var panels = document.querySelectorAll('.tab-panel')
    for (var j = 0; j < panels.length; j++) {
      var p = panels[j]
      p.classList.toggle('active', p.id === 'tab-' + tab)
    }
    if (tab === 'queue') refreshStatus()
    if (tab === 'history') refreshHistory()
    resizePanel()
  }

  // ── 驱动器与媒体库下拉渲染 ──

  function populateDriveSelects() {
    var configs = [
      ['map-drive-id', '全部网盘（通配）'],
      ['prev-drive-id', '不限网盘'],
      ['test-drive-id', '不限网盘'],
    ]
    for (var i = 0; i < configs.length; i++) {
      var el = document.getElementById(configs[i][0])
      if (!el) continue
      var current = el.value
      var html = '<option value="">' + esc(configs[i][1]) + '</option>'
      for (var d = 0; d < state.drives.length; d++) {
        var drv = state.drives[d]
        var label = drv.name + ' (' + drv.drive_type + (drv.is_active ? '' : ', 未启用') + ')'
        html += '<option value="' + esc(drv.id) + '">' + esc(label) + '</option>'
      }
      el.innerHTML = html
      if (current) el.value = current
    }
  }

  function populateLibrarySelect() {
    var sel = document.getElementById('map-library-select')
    if (!sel) return
    var current = document.getElementById('map-library-id') ? document.getElementById('map-library-id').value : ''
    var html = '<option value="">自动按 Emby 路径匹配（或手动填 ID）</option>'
    for (var i = 0; i < state.libraries.length; i++) {
      var lib = state.libraries[i]
      var locs = (lib.locations && lib.locations.length) ? (' — ' + lib.locations.join(', ')) : ''
      html += '<option value="' + esc(lib.id) + '">' + esc(lib.name + ' [' + lib.id + ']' + locs) + '</option>'
    }
    sel.innerHTML = html
    if (current) sel.value = current
  }

  function onLibrarySelectChange() {
    var sel = document.getElementById('map-library-select')
    var idInput = document.getElementById('map-library-id')
    if (!sel || !idInput) return
    if (sel.value) {
      idInput.value = sel.value
    }
  }

  // ── 配置加载与保存 ──

  function applyConfigToForm(cfg) {
    state.apiKeySet = !!cfg.api_key_set
    document.getElementById('cfg-enabled').checked = !!cfg.enabled
    document.getElementById('cfg-server-url').value = cfg.server_url || ''
    document.getElementById('cfg-api-key').value = ''
    document.getElementById('cfg-clear-api-key').checked = false

    var keyBadge = document.getElementById('api-key-status')
    if (keyBadge) {
      keyBadge.textContent = state.apiKeySet ? '已保存' : '未配置'
      keyBadge.className = 'badge ' + (state.apiKeySet ? 'badge-ok' : 'badge-muted')
    }

    document.getElementById('cfg-api-prefix').value = cfg.api_prefix !== undefined ? cfg.api_prefix : '/emby'
    document.getElementById('cfg-auth-mode').value = cfg.auth_mode || 'header'
    document.getElementById('cfg-verify-ssl').checked = cfg.verify_ssl !== false
    document.getElementById('cfg-timeout-seconds').value = String(cfg.timeout_seconds || 15)
    document.getElementById('cfg-default-refresh-mode').value = cfg.default_refresh_mode || 'path_updated'
    document.getElementById('cfg-update-type').value = cfg.update_type || 'Created'

    var events = cfg.events || {}
    document.getElementById('evt-after-upload').checked = events.after_upload !== false
    document.getElementById('evt-after-transfer').checked = events.after_transfer !== false
    document.getElementById('evt-after-folder-transfer').checked = events.after_folder_transfer !== false
    document.getElementById('evt-after-sync').checked = events.after_sync !== false

    document.getElementById('cfg-media-filter-enabled').checked = cfg.media_filter_enabled !== false
    var exts = Array.isArray(cfg.media_extensions) && cfg.media_extensions.length
      ? cfg.media_extensions
      : DEFAULT_EXTENSIONS
    document.getElementById('cfg-media-extensions').value = exts.join(', ')

    document.getElementById('cfg-quiet-seconds').value = String(cfg.quiet_seconds || 15)
    document.getElementById('cfg-max-wait-seconds').value = String(cfg.max_wait_seconds || 120)
    document.getElementById('cfg-wait-transfer-idle').checked = !!cfg.wait_transfer_idle
    document.getElementById('cfg-idle-scope').value = cfg.idle_scope || 'all'
    document.getElementById('cfg-post-idle-delay').value = String(
      cfg.post_idle_delay_seconds !== undefined ? cfg.post_idle_delay_seconds : 5
    )

    state.mappings = Array.isArray(cfg.mappings) ? cfg.mappings.slice() : []
    renderMappings()
  }

  function collectFormPayload() {
    var extsRaw = document.getElementById('cfg-media-extensions').value || ''
    var exts = extsRaw
      .split(/[,;\s]+/)
      .map(function (s) { return s.replace(/^\.+/, '').trim().toLowerCase() })
      .filter(Boolean)

    return {
      enabled: document.getElementById('cfg-enabled').checked,
      server_url: document.getElementById('cfg-server-url').value.trim(),
      api_key: document.getElementById('cfg-api-key').value.trim(),
      clear_api_key: document.getElementById('cfg-clear-api-key').checked,
      api_prefix: document.getElementById('cfg-api-prefix').value.trim(),
      auth_mode: document.getElementById('cfg-auth-mode').value,
      verify_ssl: document.getElementById('cfg-verify-ssl').checked,
      timeout_seconds: Number(document.getElementById('cfg-timeout-seconds').value || 15),
      default_refresh_mode: document.getElementById('cfg-default-refresh-mode').value,
      update_type: document.getElementById('cfg-update-type').value,
      events: {
        after_upload: document.getElementById('evt-after-upload').checked,
        after_transfer: document.getElementById('evt-after-transfer').checked,
        after_folder_transfer: document.getElementById('evt-after-folder-transfer').checked,
        after_sync: document.getElementById('evt-after-sync').checked,
      },
      media_filter_enabled: document.getElementById('cfg-media-filter-enabled').checked,
      media_extensions: exts,
      quiet_seconds: Number(document.getElementById('cfg-quiet-seconds').value || 15),
      max_wait_seconds: Number(document.getElementById('cfg-max-wait-seconds').value || 120),
      wait_transfer_idle: document.getElementById('cfg-wait-transfer-idle').checked,
      idle_scope: document.getElementById('cfg-idle-scope').value,
      post_idle_delay_seconds: Number(document.getElementById('cfg-post-idle-delay').value || 0),
      mappings: state.mappings.slice(),
    }
  }

  function loadConfig() {
    apiFetch('GET', '/emby-refresh/config')
      .then(function (res) {
        state.drives = Array.isArray(res.drives) ? res.drives : []
        populateDriveSelects()
        applyConfigToForm(res.config || {})
        resizePanel()
      })
      .catch(function (err) {
        setFeedback('save-feedback', '加载配置失败：' + err.message, true)
      })
  }

  function saveConfig() {
    var payload = collectFormPayload()
    setFeedback('save-feedback', '正在保存...', false)
    apiFetch('POST', '/emby-refresh/config', payload)
      .then(function (res) {
        applyConfigToForm(res.config || {})
        setFeedback('save-feedback', '配置已保存', false)
        showToast('Emby 刷新配置已保存', 'success')
        resizePanel()
      })
      .catch(function (err) {
        setFeedback('save-feedback', err.message, true)
        showToast(err.message, 'error')
      })
  }

  // ── 连接测试与拉取媒体库 ──

  function probeBody() {
    return {
      server_url: document.getElementById('cfg-server-url').value.trim(),
      api_key: document.getElementById('cfg-api-key').value.trim(),
      clear_api_key: document.getElementById('cfg-clear-api-key').checked,
      api_prefix: document.getElementById('cfg-api-prefix').value.trim(),
      auth_mode: document.getElementById('cfg-auth-mode').value,
      verify_ssl: document.getElementById('cfg-verify-ssl').checked,
      timeout_seconds: Number(document.getElementById('cfg-timeout-seconds').value || 15),
    }
  }

  function testConnection() {
    setFeedback('conn-feedback', '正在测试连接...', false)
    apiFetch('POST', '/emby-refresh/test-connection', probeBody())
      .then(function (res) {
        if (res.ok) {
          var info = res.info || {}
          var label = (info.server_name || 'Emby') + (info.version ? (' v' + info.version) : '')
          setFeedback('conn-feedback', '连接成功：' + label, false)
          showToast('Emby 连接成功：' + label, 'success')
        } else {
          setFeedback('conn-feedback', res.error || '连接失败', true)
          showToast(res.error || '连接失败', 'error')
        }
      })
      .catch(function (err) {
        setFeedback('conn-feedback', err.message, true)
        showToast(err.message, 'error')
      })
  }

  function fetchLibraries() {
    setFeedback('conn-feedback', '正在拉取 Emby 媒体库...', false)
    apiFetch('POST', '/emby-refresh/libraries', probeBody())
      .then(function (res) {
        if (!res.ok) {
          setFeedback('conn-feedback', res.error || '拉取媒体库失败', true)
          return
        }
        state.libraries = Array.isArray(res.libraries) ? res.libraries : []
        renderLibraries()
        populateLibrarySelect()
        setFeedback('conn-feedback', '已加载 ' + state.libraries.length + ' 个媒体库', false)
        resizePanel()
      })
      .catch(function (err) {
        setFeedback('conn-feedback', err.message, true)
      })
  }

  function renderLibraries() {
    var box = document.getElementById('libraries-box')
    var list = document.getElementById('libraries-list')
    if (!box || !list) return
    box.style.display = 'flex'
    if (!state.libraries.length) {
      list.innerHTML = '<div class="empty-inline">Emby 暂未配置媒体库</div>'
      return
    }
    var html = ''
    for (var i = 0; i < state.libraries.length; i++) {
      var lib = state.libraries[i]
      var locs = (lib.locations && lib.locations.length) ? lib.locations.join(' | ') : '无本地路径'
      html += (
        '<div class="lib-item">' +
          '<div class="item-main">' +
            '<div class="item-title">' +
              '<span>' + esc(lib.name || '未命名') + '</span>' +
              '<span class="badge badge-muted">ID: ' + esc(lib.id || '—') + '</span>' +
              (lib.collection_type ? '<span class="badge badge-primary">' + esc(lib.collection_type) + '</span>' : '') +
            '</div>' +
            '<div class="item-sub">路径：' + esc(locs) + '</div>' +
          '</div>' +
          '<div class="item-actions">' +
            '<button type="button" class="btn btn-xs btn-secondary" onclick="App.addLibraryAsMapping(' + i + ')">添加为映射</button>' +
          '</div>' +
        '</div>'
      )
    }
    list.innerHTML = html
  }

  function addLibraryAsMapping(index) {
    var lib = state.libraries[index]
    if (!lib) return
    openMappingEditor(null, {
      name: lib.name || '',
      emby_prefix: (lib.locations && lib.locations[0]) || '',
      library_id: lib.id || '',
      library_name: lib.name || '',
    })
  }

  // ── 映射规则列表与编辑器 ──

  function driveDisplayName(driveId, savedName) {
    if (!driveId) return '全部网盘'
    for (var i = 0; i < state.drives.length; i++) {
      if (Number(state.drives[i].id) === Number(driveId)) {
        return state.drives[i].name
      }
    }
    return savedName || ('网盘 #' + driveId)
  }

  function renderMappings() {
    var el = document.getElementById('mapping-list')
    if (!el) return
    if (!state.mappings.length) {
      el.innerHTML = '<div class="empty-inline">暂未配置映射规则，请点击右上角「添加映射规则」</div>'
      return
    }
    var html = ''
    for (var i = 0; i < state.mappings.length; i++) {
      var r = state.mappings[i]
      var title = r.name || ('规则 #' + (i + 1))
      var statusTag = r.enabled !== false
        ? '<span class="badge badge-ok">启用</span>'
        : '<span class="badge badge-muted">停用</span>'
      var driveTag = '<span class="badge badge-primary">' + esc(driveDisplayName(r.drive_id, r.drive_name)) + '</span>'
      var modeTag = '<span class="badge badge-muted">' + esc(modeLabel(r.refresh_mode || 'inherit')) + '</span>'
      var targetDesc = (r.cloud_prefix || '/') + ' → ' + (r.emby_prefix || ('[媒体库 ' + (r.library_name || r.library_id) + ']'))
      var extra = []
      if (r.library_id) extra.push('媒体库: ' + (r.library_name || r.library_id))
      if (Number(r.dir_depth || 0) > 0) extra.push('折叠深度: ' + r.dir_depth)
      if (r.notify_target === 'file') extra.push('粒度: 文件')

      html += (
        '<div class="map-item">' +
          '<div class="item-main">' +
            '<div class="item-title">' +
              '<span>' + esc(title) + '</span>' +
              statusTag + driveTag + modeTag +
            '</div>' +
            '<div class="item-sub">' + esc(targetDesc) + (extra.length ? (' · ' + esc(extra.join(' | '))) : '') + '</div>' +
          '</div>' +
          '<div class="item-actions">' +
            '<button type="button" class="btn btn-xs btn-secondary" onclick="App.toggleMapping(' + i + ')">' + (r.enabled !== false ? '停用' : '启用') + '</button>' +
            '<button type="button" class="btn btn-xs btn-secondary" onclick="App.editMapping(' + i + ')">编辑</button>' +
            '<button type="button" class="btn btn-xs btn-danger" onclick="App.deleteMapping(' + i + ')">删除</button>' +
          '</div>' +
        '</div>'
      )
    }
    el.innerHTML = html
  }

  function openMappingEditor(ruleId, prefill) {
    state.editingMappingId = ruleId || null
    var target = null
    if (ruleId) {
      for (var i = 0; i < state.mappings.length; i++) {
        if (state.mappings[i].id === ruleId) {
          target = state.mappings[i]
          break
        }
      }
    }
    var src = target || prefill || {}
    document.getElementById('mapping-editor-title').textContent = target ? '编辑映射规则' : '新增映射规则'
    document.getElementById('map-name').value = src.name || ''
    document.getElementById('map-enabled').checked = src.enabled !== false
    document.getElementById('map-drive-id').value = src.drive_id ? String(src.drive_id) : ''
    document.getElementById('map-cloud-prefix').value = src.cloud_prefix || '/'
    document.getElementById('map-emby-prefix').value = src.emby_prefix || ''
    document.getElementById('map-path-style').value = src.path_style || 'auto'
    document.getElementById('map-refresh-mode').value = src.refresh_mode || 'inherit'
    document.getElementById('map-library-id').value = src.library_id || ''
    populateLibrarySelect()
    document.getElementById('map-dir-depth').value = String(src.dir_depth || 0)
    document.getElementById('map-notify-target').value = src.notify_target || 'dir'
    document.getElementById('mapping-editor').style.display = 'flex'
    resizePanel()
  }

  function closeMappingEditor() {
    state.editingMappingId = null
    document.getElementById('mapping-editor').style.display = 'none'
    resizePanel()
  }

  function editMapping(index) {
    var rule = state.mappings[index]
    if (rule) openMappingEditor(rule.id)
  }

  function toggleMapping(index) {
    var rule = state.mappings[index]
    if (!rule) return
    rule.enabled = rule.enabled === false
    renderMappings()
  }

  function deleteMapping(index) {
    state.mappings.splice(index, 1)
    renderMappings()
    resizePanel()
  }

  function saveMapping() {
    var driveIdRaw = document.getElementById('map-drive-id').value
    var driveId = driveIdRaw ? Number(driveIdRaw) : null
    var libId = document.getElementById('map-library-id').value.trim()
    var libName = ''
    for (var i = 0; i < state.libraries.length; i++) {
      if (state.libraries[i].id === libId) {
        libName = state.libraries[i].name || ''
        break
      }
    }
    var cloudPrefix = document.getElementById('map-cloud-prefix').value.trim() || '/'
    var embyPrefix = document.getElementById('map-emby-prefix').value.trim()
    var mode = document.getElementById('map-refresh-mode').value
    var effectiveMode = mode === 'inherit'
      ? document.getElementById('cfg-default-refresh-mode').value
      : mode

    if (!embyPrefix && !(effectiveMode === 'library_refresh' && libId)) {
      showToast('请填写 Emby 映射前缀路径（或仅媒体库刷新模式下指定媒体库 ID）', 'error')
      return
    }

    var rule = {
      id: state.editingMappingId || ('rule_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 6)),
      name: document.getElementById('map-name').value.trim(),
      enabled: document.getElementById('map-enabled').checked,
      drive_id: driveId,
      drive_name: driveId ? driveDisplayName(driveId, '') : '',
      cloud_prefix: cloudPrefix,
      emby_prefix: embyPrefix,
      path_style: document.getElementById('map-path-style').value,
      refresh_mode: mode,
      library_id: libId,
      library_name: libName,
      dir_depth: Number(document.getElementById('map-dir-depth').value || 0),
      notify_target: document.getElementById('map-notify-target').value,
    }

    if (state.editingMappingId) {
      for (var j = 0; j < state.mappings.length; j++) {
        if (state.mappings[j].id === state.editingMappingId) {
          state.mappings[j] = rule
          break
        }
      }
    } else {
      state.mappings.push(rule)
    }

    renderMappings()
    closeMappingEditor()
  }

  function previewMapping() {
    var box = document.getElementById('preview-result')
    if (!box) return
    var driveVal = document.getElementById('prev-drive-id').value
    var cloudPath = document.getElementById('prev-cloud-path').value.trim() || '/'
    var filename = document.getElementById('prev-filename').value.trim()

    apiFetch('POST', '/emby-refresh/preview-mapping', {
      drive_id: driveVal ? Number(driveVal) : null,
      cloud_path: cloudPath,
      filename: filename,
      config: collectFormPayload(),
    })
      .then(function (res) {
        box.style.display = 'block'
        if (filename && !res.media_ok) {
          box.innerHTML = '<span class="badge badge-warn">已过滤</span> 文件 <strong>' + esc(filename) + '</strong> 不在媒体扩展名列表中，不会触发刷新。'
          return
        }
        if (!res.matched) {
          box.innerHTML = '<span class="badge badge-muted">未命中</span> 未匹配到已启用的映射规则。'
          return
        }
        var m = res.matched
        box.innerHTML = (
          '<div><span class="badge badge-ok">命中规则</span> <strong>' + esc(m.rule_name || m.rule_id) + '</strong>' +
          ' · 模式：<strong>' + esc(modeLabel(m.refresh_mode)) + '</strong></div>' +
          '<div class="item-sub">目标 Emby 路径：<code>' + esc(m.emby_path || '（仅刷新媒体库）') + '</code>' +
          (m.library_id ? (' · 媒体库：' + esc(m.library_name || m.library_id)) : '') + '</div>'
        )
        resizePanel()
      })
      .catch(function (err) {
        box.style.display = 'block'
        box.innerHTML = '<span class="badge badge-err">校验失败</span> ' + esc(err.message)
      })
  }

  // ── Tab 2: 队列与手动测试 ──

  function setTestMode(mode) {
    state.testMode = mode
    document.getElementById('test-mode-cloud').classList.toggle('active', mode === 'cloud')
    document.getElementById('test-mode-direct').classList.toggle('active', mode === 'direct')
    document.getElementById('test-cloud-fields').style.display = mode === 'cloud' ? 'grid' : 'none'
    document.getElementById('test-direct-fields').style.display = mode === 'direct' ? 'grid' : 'none'
    resizePanel()
  }

  function runTestRefresh() {
    var payload = {
      refresh_mode: document.getElementById('test-refresh-mode').value,
    }
    if (state.testMode === 'cloud') {
      var did = document.getElementById('test-drive-id').value
      payload.drive_id = did ? Number(did) : null
      payload.cloud_path = document.getElementById('test-cloud-path').value.trim()
      payload.filename = document.getElementById('test-filename').value.trim()
    } else {
      payload.emby_path = document.getElementById('test-emby-path').value.trim()
      payload.library_id = document.getElementById('test-library-id').value.trim()
    }

    setFeedback('test-refresh-result', '正在发送刷新请求...', false)
    apiFetch('POST', '/emby-refresh/test-refresh', payload)
      .then(function (res) {
        if (res.ok) {
          setFeedback('test-refresh-result', '刷新成功（' + modeLabel(res.actual_mode) + '）', false)
          showToast('Emby 刷新通知发送成功', 'success')
        } else {
          setFeedback('test-refresh-result', res.message || '发送失败', true)
          showToast(res.message || '发送失败', 'error')
        }
        refreshStatus()
      })
      .catch(function (err) {
        setFeedback('test-refresh-result', err.message, true)
        showToast(err.message, 'error')
      })
  }

  function refreshStatus() {
    apiFetch('GET', '/emby-refresh/status?limit=50&offset=0')
      .then(function (res) {
        renderStatus(res)
        resizePanel()
      })
      .catch(function (err) {
        showToast('读取队列状态失败：' + err.message, 'error')
      })
  }

  function renderStatus(res) {
    document.getElementById('kpi-enabled').textContent = res.enabled ? '已启用' : '未启用'
    document.getElementById('kpi-server').textContent = res.server_configured ? 'Emby 已配置' : '待配置服务器/密钥'

    var stats = res.stats || {}
    document.getElementById('kpi-pending').textContent = String(res.pending_count || 0)
    document.getElementById('kpi-skipped').textContent =
      '过滤非媒体 ' + (stats.skipped_non_media || 0) + ' · 未映射 ' + (stats.skipped_unmapped || 0)

    var ta = res.transfer_active || { total: 0, upload: 0, transfer: 0 }
    var idle = res.idle || {}
    document.getElementById('kpi-transfer').textContent = ta.total > 0 ? ('活跃 ' + ta.total) : '空闲'
    document.getElementById('kpi-idle-sub').textContent = idle.waiting
      ? (idle.reason || '等待空闲')
      : ('上传 ' + (ta.upload || 0) + ' · 转存 ' + (ta.transfer || 0))

    document.getElementById('kpi-history').textContent = String(res.history_count || 0)
    document.getElementById('kpi-db-size').textContent = formatSize(res.bytes || 0)

    var banner = document.getElementById('status-banner')
    if (banner) {
      if (res.paused) {
        banner.style.display = 'block'
        banner.className = 'status-banner error'
        banner.textContent = '鉴权已暂停：' + (res.server_error || '请更新 API Key 后重试')
      } else if (res.error) {
        banner.style.display = 'block'
        banner.className = 'status-banner error'
        banner.textContent = res.error
      } else if (idle.waiting && idle.reason) {
        banner.style.display = 'block'
        banner.className = 'status-banner'
        banner.textContent = idle.reason
      } else {
        banner.style.display = 'none'
      }
    }

    var queueEl = document.getElementById('queue-list')
    var rows = Array.isArray(res.rows) ? res.rows : []
    if (!rows.length) {
      queueEl.innerHTML = '<div class="empty-inline">当前暂无待处理刷新批次</div>'
      return
    }
    var html = ''
    for (var i = 0; i < rows.length; i++) {
      var r = rows[i]
      var target = r.emby_path || ('[媒体库 ' + (r.library_name || r.library_id || '自动匹配') + ']')
      var canRetry = ['retry', 'exhausted', 'failed', 'auth'].indexOf(r.status) !== -1
      html += (
        '<div class="queue-item">' +
          '<div class="item-main">' +
            '<div class="item-title">' +
              statusBadge(r.status) +
              '<span>' + esc(target) + '</span>' +
              '<span class="badge badge-muted">' + esc(modeLabel(r.refresh_mode)) + '</span>' +
              '<span class="badge badge-muted">文件 ' + esc(r.file_count) + ' · 尝试 ' + esc(r.attempts) + '</span>' +
            '</div>' +
            '<div class="item-sub">云端：' + esc(r.cloud_path) +
              (r.drive_name ? (' · 网盘：' + esc(r.drive_name)) : '') +
              ' · 下次执行：' + esc(formatTime(r.due)) +
              (r.error ? (' · 错误：' + esc(r.error)) : '') +
            '</div>' +
          '</div>' +
          '<div class="item-actions">' +
            (canRetry ? '<button type="button" class="btn btn-xs btn-secondary" onclick="App.retryBatch(' + r.id + ')">重试</button>' : '') +
            (r.status !== 'sending' ? '<button type="button" class="btn btn-xs btn-danger" onclick="App.cancelBatch(' + r.id + ')">取消</button>' : '') +
          '</div>' +
        '</div>'
      )
    }
    queueEl.innerHTML = html
  }

  function retryBatch(id) {
    apiFetch('POST', '/emby-refresh/retry/' + id)
      .then(function () {
        showToast('已重置为等待重试', 'success')
        refreshStatus()
      })
      .catch(function (err) {
        showToast(err.message, 'error')
      })
  }

  function cancelBatch(id) {
    apiFetch('POST', '/emby-refresh/cancel/' + id)
      .then(function () {
        showToast('已取消该批次', 'info')
        refreshStatus()
      })
      .catch(function (err) {
        showToast(err.message, 'error')
      })
  }

  // ── Tab 3: 历史分页与清理 ──

  function refreshHistory() {
    apiFetch('GET', '/emby-refresh/status?limit=' + state.historyLimit + '&offset=' + state.historyOffset)
      .then(function (res) {
        state.historyTotal = Number(res.history_count || 0)
        renderHistory(res.history || [])
        resizePanel()
      })
      .catch(function (err) {
        showToast('加载历史失败：' + err.message, 'error')
      })
  }

  function renderHistory(items) {
    var list = document.getElementById('history-list')
    var pageEl = document.getElementById('history-page-info')
    var prevBtn = document.getElementById('btn-history-prev')
    var nextBtn = document.getElementById('btn-history-next')

    var page = Math.floor(state.historyOffset / state.historyLimit) + 1
    var totalPages = Math.max(1, Math.ceil(state.historyTotal / state.historyLimit))
    if (pageEl) pageEl.textContent = '第 ' + page + ' / ' + totalPages + ' 页（共 ' + state.historyTotal + ' 条）'
    if (prevBtn) prevBtn.disabled = state.historyOffset <= 0
    if (nextBtn) nextBtn.disabled = (state.historyOffset + state.historyLimit) >= state.historyTotal

    if (!items.length) {
      list.innerHTML = '<div class="empty-inline">暂无历史记录</div>'
      return
    }
    var html = ''
    for (var i = 0; i < items.length; i++) {
      var h = items[i]
      var target = h.emby_path || ('[媒体库 ' + (h.library_name || h.library_id || '—') + ']')
      html += (
        '<div class="hist-item">' +
          '<div class="item-main">' +
            '<div class="item-title">' +
              statusBadge(h.status) +
              '<span>' + esc(target) + '</span>' +
              '<span class="badge badge-muted">' + esc(modeLabel(h.actual_mode || h.refresh_mode)) + '</span>' +
              (h.http_status ? '<span class="badge badge-muted">HTTP ' + esc(h.http_status) + '</span>' : '') +
            '</div>' +
            '<div class="item-sub">时间：' + esc(formatTime(h.updated)) +
              ' · 云端：' + esc(h.cloud_path) +
              (h.drive_name ? (' · 网盘：' + esc(h.drive_name)) : '') +
              ' · 文件数：' + esc(h.file_count) +
              (h.error ? (' · 说明：' + esc(h.error)) : '') +
            '</div>' +
          '</div>' +
        '</div>'
      )
    }
    list.innerHTML = html
  }

  function prevHistoryPage() {
    state.historyOffset = Math.max(0, state.historyOffset - state.historyLimit)
    refreshHistory()
  }

  function nextHistoryPage() {
    if (state.historyOffset + state.historyLimit < state.historyTotal) {
      state.historyOffset += state.historyLimit
      refreshHistory()
    }
  }

  function openClearConfirm() {
    document.getElementById('confirm-modal').style.display = 'flex'
  }

  function closeConfirmModal() {
    document.getElementById('confirm-modal').style.display = 'none'
  }

  function confirmClearHistory() {
    apiFetch('POST', '/emby-refresh/history/clear')
      .then(function () {
        closeConfirmModal()
        state.historyOffset = 0
        showToast('历史记录已清空', 'success')
        refreshHistory()
      })
      .catch(function (err) {
        showToast(err.message, 'error')
      })
  }

  window.App = {
    switchTab: switchTab,
    loadConfig: loadConfig,
    saveConfig: saveConfig,
    testConnection: testConnection,
    fetchLibraries: fetchLibraries,
    addLibraryAsMapping: addLibraryAsMapping,
    openMappingEditor: openMappingEditor,
    closeMappingEditor: closeMappingEditor,
    onLibrarySelectChange: onLibrarySelectChange,
    editMapping: editMapping,
    toggleMapping: toggleMapping,
    deleteMapping: deleteMapping,
    saveMapping: saveMapping,
    previewMapping: previewMapping,
    setTestMode: setTestMode,
    runTestRefresh: runTestRefresh,
    refreshStatus: refreshStatus,
    retryBatch: retryBatch,
    cancelBatch: cancelBatch,
    refreshHistory: refreshHistory,
    prevHistoryPage: prevHistoryPage,
    nextHistoryPage: nextHistoryPage,
    openClearConfirm: openClearConfirm,
    closeConfirmModal: closeConfirmModal,
    confirmClearHistory: confirmClearHistory,
  }
})()
