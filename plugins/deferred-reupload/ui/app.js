/**
 * 暂缓传输一键重传插件 — 前端交互逻辑
 *
 * 支持两种入口：
 *   1. 独立入口（Standalone）：暂缓任务列表 + 预检试跑 + 一键重传（SSE）+ 定时规则 + 执行历史
 *   2. 仪表盘卡片（dashboard.widget）：实时汇总 + 一键重传全部暂缓任务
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

  var state = {
    isWidget: false,
    activeTab: 'tasks',
    mode: 'direct',
    widgetMode: 'direct',
    kindFilter: 'all',
    statusFilter: 'all',
    driveFilter: '',
    search: '',
    drives: [],
    summary: {
      total_count: 0,
      total_bytes: 0,
      upload_count: 0,
      transfer_count: 0,
      quota_pending_count: 0,
      deferred_count: 0,
      by_drive: [],
    },
    items: [],
    selectedKeys: {},
    preflightMap: {},
    preflightSummary: null,
    executing: false,
    currentRunId: null,
    execAbort: null,
    failedRefs: [],
    widgetPreview: [],
    schedules: [],
    editingScheduleId: null,
    historyItems: [],
    historyTotal: 0,
    historyOffset: 0,
    historyLimit: 20,
    expandedHistory: {},
  }

  var _searchTimer = null

  // ── Init ──

  DriveCat.onInit(function (ctx) {
    state.isWidget = !!(ctx && ctx.position === 'dashboard.widget')
    var appEl = document.getElementById('app')
    var widgetRoot = document.getElementById('widget-root')
    var standaloneRoot = document.getElementById('standalone-root')

    if (state.isWidget) {
      if (appEl) appEl.classList.add('widget-mode')
      if (document.documentElement && document.documentElement.style) {
        document.documentElement.style.height = 'auto'
      }
      if (document.body && document.body.style) {
        document.body.style.height = 'auto'
      }
      if (standaloneRoot) standaloneRoot.hidden = true
      if (widgetRoot) widgetRoot.hidden = false
      refreshWidget()
      return
    }

    if (widgetRoot) widgetRoot.hidden = true
    if (standaloneRoot) standaloneRoot.hidden = false

    if (typeof window.DriveCatDropdown !== 'undefined' && window.DriveCatDropdown.enhance) {
      var sel = document.getElementById('filter-drive')
      if (sel) window.DriveCatDropdown.enhance(sel)
    }

    refresh()
  })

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
    var pad = function (v) { return v < 10 ? '0' + v : String(v) }
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
      ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes())
  }

  function getSelectedItems() {
    var out = []
    for (var i = 0; i < state.items.length; i++) {
      var it = state.items[i]
      if (state.selectedKeys[it.key]) out.push(it)
    }
    return out
  }

  function statusLabel(st) {
    if (st === 'quota_pending') return '配额暂缓'
    if (st === 'deferred') return '顺延'
    return st || '未知'
  }

  function kindLabel(kind) {
    return kind === 'upload' ? '本地上传' : '跨盘转存'
  }

  function postActionBadge(item) {
    if (item.kind !== 'upload') return ''
    var act = item.post_action || 'keep'
    if (act === 'delete') return '<span class="badge badge-post-delete">传后删本地</span>'
    if (act === 'move') return '<span class="badge badge-post-move">传后归档</span>'
    return '<span class="badge badge-post-keep">保留本地</span>'
  }

  function preflightBadge(key) {
    var res = state.preflightMap[key]
    if (!res) return ''
    var map = {
      ready: { cls: 'badge-ready', text: '预检通过' },
      warning: { cls: 'badge-warning', text: '有提醒' },
      unready: { cls: 'badge-unready', text: '不可传' },
      skip: { cls: 'badge-skip', text: '已跳过' },
    }
    var info = map[res.status] || { cls: 'badge-skip', text: res.status }
    return '<span class="badge ' + info.cls + '" title="' + esc(res.reason || '') + '">' + info.text + '</span>'
  }

  // ── 独立视图：数据加载与筛选 ──

  function refresh() {
    var qs = '?kind=' + encodeURIComponent(state.kindFilter) +
      '&status=' + encodeURIComponent(state.statusFilter) +
      '&search=' + encodeURIComponent(state.search)
    if (state.driveFilter) {
      qs += '&drive_id=' + encodeURIComponent(state.driveFilter)
    }
    return DriveCat.api('GET', '/reupload/tasks' + qs).then(function (data) {
      state.summary = data.summary || state.summary
      state.items = data.items || []
      state.drives = data.drives || []

      // 默认仅保留仍存在项的选中状态；首次或空选择时默认全选当前列表
      var nextSel = {}
      var hadKeys = Object.keys(state.selectedKeys).length > 0
      state.items.forEach(function (it) {
        if (!hadKeys || state.selectedKeys[it.key]) nextSel[it.key] = true
      })
      state.selectedKeys = nextSel

      renderDriveSelect()
      renderSummary()
      renderTaskList()
      updateSelectionControls()
      resizePanel()
    }).catch(function (err) {
      DriveCat.toast('加载暂缓任务失败: ' + (err && err.message ? err.message : err), 'error')
    })
  }

  function renderDriveSelect() {
    var sel = document.getElementById('filter-drive')
    if (!sel) return
    var prev = state.driveFilter
    var html = '<option value="">全部目标网盘</option>'
    state.drives.forEach(function (d) {
      html += '<option value="' + esc(d.id) + '">' + esc(d.name) + (d.is_active ? '' : ' (已禁用)') + '</option>'
    })
    sel.innerHTML = html
    sel.value = prev
  }

  function renderSummary() {
    var s = state.summary || {}
    var elTotal = document.getElementById('kpi-total')
    var elSub = document.getElementById('kpi-status-sub')
    var elBytes = document.getElementById('kpi-bytes')
    var elUp = document.getElementById('kpi-upload')
    var elTr = document.getElementById('kpi-transfer')

    if (elTotal) elTotal.textContent = String(s.total_count || 0)
    if (elSub) {
      elSub.textContent = '配额暂缓 ' + (s.quota_pending_count || 0) + ' · 顺延 ' + (s.deferred_count || 0)
    }
    if (elBytes) elBytes.textContent = formatSize(s.total_bytes || 0)
    if (elUp) elUp.textContent = String(s.upload_count || 0)
    if (elTr) elTr.textContent = String(s.transfer_count || 0)
  }

  function renderTaskList() {
    var listEl = document.getElementById('task-list')
    var metaEl = document.getElementById('task-list-meta')
    if (!listEl) return

    if (metaEl) metaEl.textContent = state.items.length + ' 项'

    if (!state.items.length) {
      listEl.innerHTML = '<div class="empty-box">当前筛选条件下暂无暂缓（quota_pending / deferred）任务</div>'
      return
    }

    var html = state.items.map(function (it) {
      var checked = state.selectedKeys[it.key] ? ' checked' : ''
      var kindCls = it.kind === 'upload' ? 'badge-upload' : 'badge-transfer'
      var stCls = it.status === 'quota_pending' ? 'badge-qp' : 'badge-def'
      var pathDesc = it.kind === 'upload'
        ? esc(it.local_path) + ' → ' + esc(it.target_drive_name || ('网盘#' + (it.target_drive_id || '?'))) + ':' + esc(it.remote_path || '/')
        : esc(it.source_drive_name || ('源#' + (it.source_drive_id || '?'))) + ':' + esc(it.source_path) +
          ' → ' + esc(it.target_drive_name || ('目标#' + (it.target_drive_id || '?'))) + ':' + esc(it.target_path || '/')
      var ruleName = it.watch_rule_name || it.sync_rule_name || it.balance_rule_name || ''
      var pf = state.preflightMap[it.key]
      var pfMsg = pf && pf.status !== 'ready' ? (' · 预检：' + pf.reason) : ''

      return '<div class="task-row">' +
        '<input type="checkbox" class="task-check" data-key="' + esc(it.key) + '"' + checked + '>' +
        '<div class="task-main">' +
          '<div class="task-title-line">' +
            '<span class="badge ' + kindCls + '">' + kindLabel(it.kind) + '</span>' +
            '<span class="badge ' + stCls + '">' + statusLabel(it.status) + '</span>' +
            postActionBadge(it) +
            preflightBadge(it.key) +
            '<span class="task-filename">' + esc(it.filename || it.key) + '</span>' +
          '</div>' +
          '<div class="task-meta-line">' + pathDesc + (ruleName ? (' · 规则: ' + esc(ruleName)) : '') + '</div>' +
          ((it.error_message || pfMsg)
            ? '<div class="task-error-line">' + esc((it.error_message || '') + pfMsg) + '</div>'
            : '') +
        '</div>' +
        '<div class="task-right">' +
          '<span class="task-size">' + formatSize(it.file_size) + '</span>' +
          '<span class="hint">重试 ' + (it.retry_count || 0) + ' 次</span>' +
        '</div>' +
      '</div>'
    }).join('')

    listEl.innerHTML = html
    var checks = listEl.querySelectorAll('.task-check')
    for (var i = 0; i < checks.length; i++) {
      (function (cb) {
        cb.addEventListener('change', function () {
          var key = cb.getAttribute('data-key')
          if (cb.checked) state.selectedKeys[key] = true
          else delete state.selectedKeys[key]
          updateSelectionControls()
        })
      })(checks[i])
    }
  }

  function updateSelectionControls() {
    var selected = getSelectedItems()
    var count = selected.length
    var bytes = selected.reduce(function (acc, it) { return acc + Number(it.file_size || 0) }, 0)

    var subEl = document.getElementById('kpi-selected-sub')
    if (subEl) subEl.textContent = '已选 ' + count + ' 项 (' + formatSize(bytes) + ')'

    var execBtn = document.getElementById('btn-execute')
    if (execBtn) {
      execBtn.textContent = state.executing ? '重传执行中...' : ('一键重传选中 (' + count + ')')
      execBtn.disabled = state.executing || count === 0
    }

    var preBtn = document.getElementById('btn-preflight')
    if (preBtn) preBtn.disabled = state.executing || state.items.length === 0

    var checkAll = document.getElementById('check-all-tasks')
    if (checkAll) {
      checkAll.checked = state.items.length > 0 && count === state.items.length
    }
  }

  function toggleAllTasks(checked) {
    state.selectedKeys = {}
    if (checked) {
      state.items.forEach(function (it) { state.selectedKeys[it.key] = true })
    }
    renderTaskList()
    updateSelectionControls()
  }

  function setKindFilter(kind) {
    state.kindFilter = kind
    var btns = document.querySelectorAll('#kind-filter-group .pill-btn')
    for (var i = 0; i < btns.length; i++) {
      btns[i].classList.toggle('active', btns[i].getAttribute('data-kind') === kind)
    }
    state.selectedKeys = {}
    refresh()
  }

  function setStatusFilter(status) {
    state.statusFilter = status
    var btns = document.querySelectorAll('#status-filter-group .pill-btn')
    for (var i = 0; i < btns.length; i++) {
      btns[i].classList.toggle('active', btns[i].getAttribute('data-status') === status)
    }
    state.selectedKeys = {}
    refresh()
  }

  function onFilterChange() {
    var sel = document.getElementById('filter-drive')
    state.driveFilter = sel ? sel.value : ''
    state.selectedKeys = {}
    refresh()
  }

  function onSearchInput() {
    var inp = document.getElementById('filter-search')
    state.search = inp ? inp.value.trim() : ''
    clearTimeout(_searchTimer)
    _searchTimer = setTimeout(function () {
      state.selectedKeys = {}
      refresh()
    }, 220)
  }

  function setMode(mode) {
    state.mode = mode === 'reset_pending' ? 'reset_pending' : 'direct'
    var cards = document.querySelectorAll('.mode-card')
    for (var i = 0; i < cards.length; i++) {
      cards[i].classList.toggle('active', cards[i].getAttribute('data-mode') === state.mode)
    }
  }

  // ── 预检（Dry-Run） ──

  function runPreflight() {
    var targets = getSelectedItems()
    if (!targets.length) targets = state.items.slice()
    if (!targets.length) {
      DriveCat.toast('当前没有可预检的暂缓任务', 'warning')
      return Promise.resolve()
    }

    return DriveCat.api('POST', '/reupload/preflight', {
      items: targets.map(function (t) { return { kind: t.kind, id: t.id } }),
      mode: state.mode,
    }).then(function (res) {
      state.preflightMap = {}
      ;(res.items || []).forEach(function (r) { state.preflightMap[r.key] = r })
      state.preflightSummary = res.summary || null
      renderPreflightBanner()
      renderTaskList()
      resizePanel()
      DriveCat.toast('预检完成', 'success')
    }).catch(function (err) {
      DriveCat.toast('预检失败: ' + (err && err.message ? err.message : err), 'error')
    })
  }

  function renderPreflightBanner() {
    var banner = document.getElementById('preflight-summary')
    var readyBtn = document.getElementById('btn-select-ready')
    var s = state.preflightSummary
    if (!banner) return
    if (!s) {
      banner.style.display = 'none'
      if (readyBtn) readyBtn.style.display = 'none'
      return
    }
    banner.style.display = 'flex'
    banner.innerHTML =
      '<strong>预检结果：</strong>' +
      '<span>就绪 <b>' + (s.ready || 0) + '</b></span>' +
      '<span>提醒 <b>' + (s.warning || 0) + '</b></span>' +
      '<span>不可传 <b>' + (s.unready || 0) + '</b></span>' +
      '<span>跳过 <b>' + (s.skip || 0) + '</b></span>' +
      '<span>预计体积 <b>' + formatSize(s.ready_bytes || 0) + '</b></span>'
    if (readyBtn) {
      readyBtn.style.display = (s.ready || 0) + (s.warning || 0) > 0 ? 'inline-flex' : 'none'
    }
  }

  function selectReadyOnly() {
    state.selectedKeys = {}
    state.items.forEach(function (it) {
      var pf = state.preflightMap[it.key]
      if (pf && (pf.status === 'ready' || pf.status === 'warning')) {
        state.selectedKeys[it.key] = true
      }
    })
    renderTaskList()
    updateSelectionControls()
  }

  // ── 确认弹窗与执行（SSE） ──

  function openExecuteConfirm() {
    var selected = getSelectedItems()
    if (!selected.length) {
      DriveCat.toast('请先勾选需要重传的任务', 'warning')
      return
    }
    var totalBytes = selected.reduce(function (acc, it) { return acc + Number(it.file_size || 0) }, 0)
    var deleteCount = 0
    var moveCount = 0
    if (state.mode === 'direct') {
      selected.forEach(function (it) {
        if (it.kind === 'upload') {
          if (it.post_action === 'delete') deleteCount++
          else if (it.post_action === 'move') moveCount++
        }
      })
    }

    var modeText = state.mode === 'direct' ? '插件直传（DriveProxy）' : '重置为 pending（交由宿主队列）'
    var html = '<p>即将执行 <b>' + selected.length + '</b> 个暂缓任务（共 <b>' + formatSize(totalBytes) + '</b>），模式：<b>' + modeText + '</b>。</p>'
    if (state.mode === 'direct' && (deleteCount > 0 || moveCount > 0)) {
      html += '<div class="modal-warn-box">' +
        '⚠ 本地文件后处理提醒：本次选中的本地上传任务中，包含 ' +
        (deleteCount > 0 ? ('<b>' + deleteCount + '</b> 个「上传后删除本地文件 (delete)」') : '') +
        (deleteCount > 0 && moveCount > 0 ? ' 和 ' : '') +
        (moveCount > 0 ? ('<b>' + moveCount + '</b> 个「上传后归档移动 (move)」') : '') +
        '。插件直传成功且确认同文件无未完成多目标后，将自动执行对应后处理。' +
      '</div>'
    }

    document.getElementById('confirm-modal-title').textContent = '确认批量重传'
    document.getElementById('confirm-modal-body').innerHTML = html
    document.getElementById('confirm-modal').style.display = 'flex'
    var modalContent = document.getElementById('confirm-modal-content')
    if (modalContent && modalContent.focus) modalContent.focus()
  }

  function closeConfirmModal() {
    document.getElementById('confirm-modal').style.display = 'none'
  }

  function confirmExecute() {
    closeConfirmModal()
    var selected = getSelectedItems()
    if (!selected.length) return
    startSseExecute(selected.map(function (it) { return { kind: it.kind, id: it.id } }), false, 'manual')
  }

  function retryFailed() {
    if (!state.failedRefs.length) return
    startSseExecute(state.failedRefs.slice(), false, 'manual')
  }

  function startSseExecute(refs, allDeferred, trigger) {
    var isWidget = trigger === 'widget'
    var mode = isWidget ? state.widgetMode : state.mode
    var concEl = document.getElementById('exec-concurrency')
    var pauseEl = document.getElementById('exec-pause-ms')
    var concurrency = Math.max(1, Math.min(10, Number((concEl && concEl.value) || 2)))
    var pauseMs = Math.max(0, Math.min(60000, Number((pauseEl && pauseEl.value) || 300)))

    state.executing = true
    state.failedRefs = []
    state.currentRunId = null
    updateSelectionControls()

    if (isWidget) {
      document.getElementById('w-confirm-bar').style.display = 'none'
      document.getElementById('w-progress-box').style.display = 'flex'
      document.getElementById('w-progress-fill').style.width = '0%'
      document.getElementById('w-progress-text').textContent = '准备开始...'
      document.getElementById('w-file-progress').textContent = ''
      document.getElementById('w-btn-stop').style.display = 'inline-block'
    } else {
      document.getElementById('progress-panel').style.display = 'flex'
      document.getElementById('progress-title').textContent = '正在重传...'
      document.getElementById('progress-counter').textContent = '0 / ' + refs.length
      document.getElementById('progress-fill').style.width = '0%'
      document.getElementById('active-file-progress').textContent = ''
      document.getElementById('exec-summary').style.display = 'none'
      document.getElementById('exec-log').innerHTML = ''
      document.getElementById('progress-footer').style.display = 'none'
      document.getElementById('btn-stop').style.display = 'inline-flex'
    }
    resizePanel()

    var ctx = DriveCat.getContext ? DriveCat.getContext() : {}
    var pluginId = ctx.plugin_id || ''
    var url = API_BASE + '/api/plugins/' + pluginId + '/reupload/execute'
    var controller = typeof AbortController !== 'undefined' ? new AbortController() : null
    state.execAbort = controller

    var body = {
      items: allDeferred ? null : refs,
      all_deferred: !!allDeferred,
      mode: mode,
      concurrency: concurrency,
      pause_ms: pauseMs,
      trigger: trigger,
    }

    var finishedCount = 0
    var totalCount = refs.length

    fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Authorization: 'Bearer ' + _token,
      },
      body: JSON.stringify(body),
      signal: controller ? controller.signal : undefined,
    }).then(function (resp) {
      if (!resp.ok) throw new Error('HTTP ' + resp.status)
      return readSseStream(resp, function (ev) {
        if (ev.type === 'start') {
          state.currentRunId = ev.run_id || null
          totalCount = ev.total || totalCount
          updateProgressDisplay(isWidget, 0, totalCount, '正在初始化...')
        } else if (ev.type === 'task_start') {
          setActiveFileProgress(isWidget, '开始：' + (ev.filename || ev.key))
        } else if (ev.type === 'task_progress') {
          setActiveFileProgress(
            isWidget,
            (ev.filename || '') + ' — ' + formatSize(ev.uploaded_bytes) + ' / ' + formatSize(ev.total_bytes) + ' (' + (ev.percent || 0) + '%)'
          )
        } else if (ev.type === 'task_done') {
          finishedCount++
          updateProgressDisplay(isWidget, finishedCount, totalCount, '进行中...')
          if (ev.status === 'failed') {
            state.failedRefs.push({ kind: ev.kind, id: ev.id })
          }
          if (!isWidget) appendExecLog(ev)
        } else if (ev.type === 'done') {
          onExecuteDone(isWidget, ev)
        }
      })
    }).catch(function (err) {
      if (err && err.name === 'AbortError') {
        DriveCat.toast('已中止重传连接', 'warning')
      } else {
        DriveCat.toast('执行重传失败: ' + (err && err.message ? err.message : err), 'error')
      }
    }).finally(function () {
      state.executing = false
      state.execAbort = null
      state.currentRunId = null
      updateSelectionControls()
      if (isWidget) {
        document.getElementById('w-btn-stop').style.display = 'none'
        refreshWidget()
      } else {
        document.getElementById('btn-stop').style.display = 'none'
        refresh()
      }
      resizePanel()
    })
  }

  function readSseStream(resp, onEvent) {
    var reader = resp.body.getReader()
    var decoder = new TextDecoder('utf-8')
    var buf = ''

    function pump() {
      return reader.read().then(function (chunk) {
        if (chunk.done) return
        buf += decoder.decode(chunk.value, { stream: true })
        var parts = buf.split('\n\n')
        buf = parts.pop()
        for (var i = 0; i < parts.length; i++) {
          var lines = parts[i].split('\n')
          for (var j = 0; j < lines.length; j++) {
            var line = lines[j].trim()
            if (line.indexOf('data:') === 0) {
              var payload = line.slice(5).trim()
              if (!payload || payload === '[DONE]') continue
              try {
                onEvent(JSON.parse(payload))
              } catch (_) {}
            }
          }
        }
        return pump()
      })
    }

    return pump()
  }

  function updateProgressDisplay(isWidget, done, total, label) {
    var pct = total > 0 ? Math.min(100, Math.round((done * 100) / total)) : 100
    if (isWidget) {
      document.getElementById('w-progress-fill').style.width = pct + '%'
      document.getElementById('w-progress-text').textContent = label + ' (' + done + '/' + total + ')'
    } else {
      document.getElementById('progress-fill').style.width = pct + '%'
      document.getElementById('progress-counter').textContent = done + ' / ' + total
    }
  }

  function setActiveFileProgress(isWidget, text) {
    var id = isWidget ? 'w-file-progress' : 'active-file-progress'
    var el = document.getElementById(id)
    if (el) el.textContent = text
  }

  function appendExecLog(ev) {
    var box = document.getElementById('exec-log')
    if (!box) return
    var div = document.createElement('div')
    div.className = 'log-line ' + (ev.status || '')
    var detail = ''
    if (ev.status === 'success') {
      var paMsg = ev.post_action && ev.post_action.message ? (' · ' + ev.post_action.message) : ''
      detail = '成功 → ' + (ev.target_drive_name || '目标网盘') + paMsg
    } else if (ev.status === 'failed') {
      detail = '失败：' + (ev.error || '未知错误')
    } else {
      detail = '跳过：' + (ev.reason || '')
    }
    div.textContent = '[' + kindLabel(ev.kind) + '] ' + (ev.filename || ev.key) + ' — ' + detail
    box.appendChild(div)
  }

  function onExecuteDone(isWidget, ev) {
    var msg = '完成：成功 ' + (ev.success || 0) + '，失败 ' + (ev.failed || 0) + '，跳过 ' + (ev.skipped || 0)
    if (ev.post_action_deleted || ev.post_action_moved) {
      msg += '（本地删 ' + (ev.post_action_deleted || 0) + '，归档 ' + (ev.post_action_moved || 0) + '）'
    }
    if (isWidget) {
      document.getElementById('w-progress-fill').style.width = '100%'
      document.getElementById('w-progress-text').textContent = msg
      document.getElementById('w-file-progress').textContent = '总耗时 ' + (ev.elapsed_ms || 0) + ' ms'
    } else {
      document.getElementById('progress-title').textContent = ev.cancelled ? '重传已停止' : '重传已完成'
      document.getElementById('progress-fill').style.width = '100%'
      var sumEl = document.getElementById('exec-summary')
      sumEl.style.display = 'block'
      sumEl.className = 'exec-summary' + ((ev.failed || 0) > 0 ? ' has-errors' : '')
      sumEl.textContent = msg + ' · 已传 ' + formatSize(ev.uploaded_bytes || 0) + ' · 耗时 ' + (ev.elapsed_ms || 0) + ' ms'
      document.getElementById('progress-footer').style.display = 'flex'
      var retryBtn = document.getElementById('btn-retry-failed')
      if (state.failedRefs.length > 0) {
        retryBtn.style.display = 'inline-flex'
        retryBtn.textContent = '重试失败项 (' + state.failedRefs.length + ')'
      } else {
        retryBtn.style.display = 'none'
      }
    }
    DriveCat.toast(msg, (ev.failed || 0) > 0 ? 'warning' : 'success')
  }

  function cancelExecute() {
    DriveCat.api('POST', '/reupload/cancel', { run_id: state.currentRunId }).catch(function () {})
    if (state.execAbort) state.execAbort.abort()
  }

  function hideProgressPanel() {
    document.getElementById('progress-panel').style.display = 'none'
    resizePanel()
  }

  // ── 仪表盘小组件 (Widget) ──

  function refreshWidget() {
    return DriveCat.api('GET', '/reupload/summary').then(function (data) {
      state.summary = data.summary || state.summary
      state.widgetPreview = data.preview_items || []
      renderWidget()
      resizePanel()
    }).catch(function (err) {
      DriveCat.toast('加载暂缓概览失败: ' + (err && err.message ? err.message : err), 'error')
    })
  }

  function renderWidget() {
    var s = state.summary || {}
    document.getElementById('w-stat-total').textContent = String(s.total_count || 0)
    document.getElementById('w-stat-bytes').textContent = formatSize(s.total_bytes || 0)
    document.getElementById('w-stat-upload').textContent = String(s.upload_count || 0)
    document.getElementById('w-stat-transfer').textContent = String(s.transfer_count || 0)

    var brEl = document.getElementById('w-status-breakdown')
    brEl.innerHTML =
      '<span class="badge badge-qp">配额暂缓 ' + (s.quota_pending_count || 0) + '</span>' +
      '<span class="badge badge-def">顺延 ' + (s.deferred_count || 0) + '</span>'

    var listEl = document.getElementById('w-preview-list')
    if (!state.widgetPreview.length) {
      listEl.innerHTML = '<div class="empty-inline">当前没有待处理的暂缓任务</div>'
    } else {
      listEl.innerHTML = state.widgetPreview.map(function (it) {
        var stCls = it.status === 'quota_pending' ? 'badge-qp' : 'badge-def'
        return '<div class="widget-preview-row">' +
          '<span class="badge ' + (it.kind === 'upload' ? 'badge-upload' : 'badge-transfer') + '">' +
            (it.kind === 'upload' ? '上传' : '转存') +
          '</span>' +
          '<span class="widget-preview-name" title="' + esc(it.filename) + '">' + esc(it.filename) + '</span>' +
          '<span class="badge ' + stCls + '">' + statusLabel(it.status) + '</span>' +
          '<span>' + formatSize(it.file_size) + '</span>' +
        '</div>'
      }).join('')
    }

    var reuploadBtn = document.getElementById('w-btn-reupload')
    if (reuploadBtn) reuploadBtn.disabled = state.executing || (s.total_count || 0) === 0
  }

  function setWidgetMode(mode) {
    state.widgetMode = mode === 'reset_pending' ? 'reset_pending' : 'direct'
    document.getElementById('w-mode-direct').classList.toggle('active', state.widgetMode === 'direct')
    document.getElementById('w-mode-reset').classList.toggle('active', state.widgetMode === 'reset_pending')
  }

  function runWidgetPreflight() {
    return DriveCat.api('POST', '/reupload/preflight', {
      items: null,
      mode: state.widgetMode,
    }).then(function (res) {
      var s = res.summary || {}
      document.getElementById('w-progress-box').style.display = 'flex'
      document.getElementById('w-progress-fill').style.width = '100%'
      document.getElementById('w-progress-text').textContent =
        '预检：就绪 ' + (s.ready || 0) + ' · 提醒 ' + (s.warning || 0) + ' · 不可传 ' + (s.unready || 0)
      document.getElementById('w-file-progress').textContent = '预计可重传 ' + formatSize(s.ready_bytes || 0)
      resizePanel()
    }).catch(function (err) {
      DriveCat.toast('预检失败: ' + (err && err.message ? err.message : err), 'error')
    })
  }

  function requestWidgetReupload() {
    var s = state.summary || {}
    if (!s.total_count) {
      DriveCat.toast('暂无暂缓任务需要重传', 'info')
      return
    }
    var modeTxt = state.widgetMode === 'direct' ? '插件直传' : '重置为 pending'
    document.getElementById('w-confirm-text').textContent =
      '确认以「' + modeTxt + '」重传全部 ' + s.total_count + ' 项（' + formatSize(s.total_bytes) + '）？'
    document.getElementById('w-confirm-bar').style.display = 'flex'
    resizePanel()
  }

  function cancelWidgetConfirm() {
    document.getElementById('w-confirm-bar').style.display = 'none'
    resizePanel()
  }

  function executeWidgetReupload() {
    startSseExecute(state.widgetPreview.slice(), true, 'widget')
  }

  // ── 顶部页签切换 ──

  function switchTab(tab) {
    state.activeTab = tab
    var btns = document.querySelectorAll('.tab-btn')
    for (var i = 0; i < btns.length; i++) {
      btns[i].classList.toggle('active', btns[i].getAttribute('data-tab') === tab)
    }
    var panels = document.querySelectorAll('.tab-panel')
    for (var j = 0; j < panels.length; j++) {
      panels[j].classList.toggle('active', panels[j].id === 'tab-' + tab)
    }
    if (tab === 'schedules') loadSchedules()
    if (tab === 'history') loadHistory()
    resizePanel()
  }

  // ── 定时规则 ──

  function loadSchedules() {
    return DriveCat.api('GET', '/reupload/schedules').then(function (res) {
      state.schedules = res.schedules || []
      renderSchedules()
      resizePanel()
    }).catch(function (err) {
      DriveCat.toast('加载定时规则失败: ' + (err && err.message ? err.message : err), 'error')
    })
  }

  function renderSchedules() {
    var el = document.getElementById('schedule-list')
    if (!el) return
    if (!state.schedules.length) {
      el.innerHTML = '<div class="empty-box">暂无定时重传规则，点击右上角「新建定时规则」开始配置</div>'
      return
    }

    el.innerHTML = state.schedules.map(function (s) {
      var cycle = s.schedule_type === 'daily'
        ? ('每日 ' + esc(s.daily_time))
        : ('每 ' + s.interval_minutes + ' 分钟')
      var modeTxt = s.mode === 'direct' ? '插件直传' : '重置 pending'
      var lastTxt = s.last_run_at
        ? ('上次：' + formatTime(s.last_run_at) + ' (' + esc(s.last_status || '') + ')')
        : '尚未执行'
      return '<div class="item-card">' +
        '<div class="item-card-head">' +
          '<div>' +
            '<strong>' + esc(s.name) + '</strong> ' +
            '<span class="badge ' + (s.enabled ? 'badge-ready' : 'badge-skip') + '">' + (s.enabled ? '已启用' : '已停用') + '</span>' +
            (s.dry_run ? ' <span class="badge badge-warning">仅试跑</span>' : '') +
            (s.running ? ' <span class="badge badge-def">执行中</span>' : '') +
          '</div>' +
          '<div class="item-card-actions">' +
            '<button type="button" class="btn btn-xs btn-secondary" onclick="App.toggleSchedule(\'' + esc(s.id) + '\')">' + (s.enabled ? '停用' : '启用') + '</button>' +
            '<button type="button" class="btn btn-xs btn-secondary" onclick="App.runScheduleNow(\'' + esc(s.id) + '\', true)">试跑预检</button>' +
            '<button type="button" class="btn btn-xs btn-primary" onclick="App.runScheduleNow(\'' + esc(s.id) + '\', false)">立即执行</button>' +
            '<button type="button" class="btn btn-xs btn-secondary" onclick="App.openScheduleModal(\'' + esc(s.id) + '\')">编辑</button>' +
            '<button type="button" class="btn btn-xs btn-danger" onclick="App.deleteSchedule(\'' + esc(s.id) + '\')">删除</button>' +
          '</div>' +
        '</div>' +
        '<div class="item-card-meta">' + cycle + ' · ' + modeTxt + ' · ' + lastTxt + '</div>' +
      '</div>'
    }).join('')
  }

  function openScheduleModal(scheduleId) {
    state.editingScheduleId = scheduleId || null
    var existing = null
    if (scheduleId) {
      for (var i = 0; i < state.schedules.length; i++) {
        if (state.schedules[i].id === scheduleId) { existing = state.schedules[i]; break }
      }
    }

    document.getElementById('schedule-modal-title').textContent = existing ? '编辑定时重传规则' : '新建定时重传规则'
    document.getElementById('sched-name').value = existing ? existing.name : ''
    document.getElementById('sched-enabled').checked = existing ? !!existing.enabled : true
    document.getElementById('sched-dry-run').checked = existing ? !!existing.dry_run : false
    var types = (existing && existing.task_types) || ['upload', 'transfer']
    document.getElementById('sched-type-upload').checked = types.indexOf('upload') >= 0
    document.getElementById('sched-type-transfer').checked = types.indexOf('transfer') >= 0
    var statuses = (existing && existing.statuses) || ['quota_pending', 'deferred']
    document.getElementById('sched-status-qp').checked = statuses.indexOf('quota_pending') >= 0
    document.getElementById('sched-status-def').checked = statuses.indexOf('deferred') >= 0
    document.getElementById('sched-mode').value = (existing && existing.mode) || 'direct'
    document.getElementById('sched-type').value = (existing && existing.schedule_type) || 'daily'
    document.getElementById('sched-daily-time').value = (existing && existing.daily_time) || '00:05'
    document.getElementById('sched-interval-minutes').value = String((existing && existing.interval_minutes) || 60)
    document.getElementById('sched-max-tasks').value = String((existing && existing.max_tasks_per_run) || 0)
    document.getElementById('sched-concurrency').value = String((existing && existing.concurrency) || 2)
    document.getElementById('sched-pause-ms').value = String(existing && existing.pause_ms != null ? existing.pause_ms : 300)

    var selectedDrives = (existing && existing.drive_ids) || []
    var drivesBox = document.getElementById('sched-drives-box')
    if (drivesBox) {
      if (!state.drives.length) {
        drivesBox.innerHTML = '<span class="hint">暂无网盘列表（留空默认处理全部网盘）</span>'
      } else {
        drivesBox.innerHTML = state.drives.map(function (d) {
          var chk = selectedDrives.indexOf(d.id) >= 0 ? ' checked' : ''
          return '<label class="checkbox-inline"><input type="checkbox" class="sched-drive-check" value="' + esc(d.id) + '"' + chk + '> ' + esc(d.name) + '</label>'
        }).join('')
      }
    }

    onScheduleTypeChange()
    document.getElementById('schedule-modal').style.display = 'flex'
    var mc = document.getElementById('schedule-modal-content')
    if (mc && mc.focus) mc.focus()
  }

  function closeScheduleModal() {
    document.getElementById('schedule-modal').style.display = 'none'
  }

  function onScheduleTypeChange() {
    var st = document.getElementById('sched-type').value
    document.getElementById('sched-daily-wrap').style.display = st === 'daily' ? 'flex' : 'none'
    document.getElementById('sched-interval-wrap').style.display = st === 'interval' ? 'flex' : 'none'
  }

  function saveSchedule() {
    var name = document.getElementById('sched-name').value.trim()
    if (!name) {
      DriveCat.toast('请输入定时规则名称', 'warning')
      return Promise.resolve()
    }
    var taskTypes = []
    if (document.getElementById('sched-type-upload').checked) taskTypes.push('upload')
    if (document.getElementById('sched-type-transfer').checked) taskTypes.push('transfer')
    if (!taskTypes.length) {
      DriveCat.toast('请至少选择一种任务类型', 'warning')
      return Promise.resolve()
    }
    var statuses = []
    if (document.getElementById('sched-status-qp').checked) statuses.push('quota_pending')
    if (document.getElementById('sched-status-def').checked) statuses.push('deferred')
    if (!statuses.length) {
      DriveCat.toast('请至少选择一种暂缓状态', 'warning')
      return Promise.resolve()
    }

    var driveIds = []
    var driveChecks = document.querySelectorAll('.sched-drive-check')
    for (var i = 0; i < driveChecks.length; i++) {
      if (driveChecks[i].checked) driveIds.push(Number(driveChecks[i].value))
    }

    var payload = {
      id: state.editingScheduleId,
      name: name,
      enabled: document.getElementById('sched-enabled').checked,
      dry_run: document.getElementById('sched-dry-run').checked,
      task_types: taskTypes,
      statuses: statuses,
      drive_ids: driveIds,
      mode: document.getElementById('sched-mode').value,
      schedule_type: document.getElementById('sched-type').value,
      daily_time: document.getElementById('sched-daily-time').value || '00:05',
      interval_minutes: Number(document.getElementById('sched-interval-minutes').value || 60),
      max_tasks_per_run: Number(document.getElementById('sched-max-tasks').value || 0),
      concurrency: Number(document.getElementById('sched-concurrency').value || 2),
      pause_ms: Number(document.getElementById('sched-pause-ms').value || 300),
    }

    return DriveCat.api('POST', '/reupload/schedules', payload).then(function () {
      closeScheduleModal()
      DriveCat.toast('定时规则已保存', 'success')
      return loadSchedules()
    }).catch(function (err) {
      DriveCat.toast('保存定时规则失败: ' + (err && err.message ? err.message : err), 'error')
    })
  }

  function toggleSchedule(id) {
    return DriveCat.api('POST', '/reupload/schedules/' + encodeURIComponent(id) + '/toggle', {}).then(function () {
      return loadSchedules()
    })
  }

  function runScheduleNow(id, dryRun) {
    return DriveCat.api('POST', '/reupload/schedules/' + encodeURIComponent(id) + '/run', { dry_run: !!dryRun }).then(function (res) {
      var h = res.history || {}
      DriveCat.toast(
        (dryRun ? '试跑完成：' : '执行完成：') + '总 ' + (h.total || 0) + '，成功 ' + (h.success || 0) + '，失败 ' + (h.failed || 0),
        (h.failed || 0) > 0 ? 'warning' : 'success'
      )
      return loadSchedules()
    }).catch(function (err) {
      DriveCat.toast('触发失败: ' + (err && err.message ? err.message : err), 'error')
    })
  }

  function deleteSchedule(id) {
    return DriveCat.api('DELETE', '/reupload/schedules/' + encodeURIComponent(id)).then(function () {
      DriveCat.toast('已删除定时规则', 'success')
      return loadSchedules()
    }).catch(function (err) {
      DriveCat.toast('删除失败: ' + (err && err.message ? err.message : err), 'error')
    })
  }

  // ── 执行历史 ──

  function loadHistory() {
    var qs = '?limit=' + state.historyLimit + '&offset=' + state.historyOffset
    return DriveCat.api('GET', '/reupload/history' + qs).then(function (res) {
      state.historyItems = res.items || []
      state.historyTotal = res.total || 0
      renderHistory()
      resizePanel()
    }).catch(function (err) {
      DriveCat.toast('加载历史失败: ' + (err && err.message ? err.message : err), 'error')
    })
  }

  function renderHistory() {
    var listEl = document.getElementById('history-list')
    var pageBar = document.getElementById('history-pagination')
    if (!listEl) return

    if (!state.historyItems.length) {
      listEl.innerHTML = '<div class="empty-box">暂无执行历史记录</div>'
      if (pageBar) pageBar.style.display = 'none'
      return
    }

    listEl.innerHTML = state.historyItems.map(function (h) {
      var stCls = h.status === 'success' || h.status === 'dry_run'
        ? 'badge-ready'
        : (h.status === 'partial_failed' ? 'badge-warning' : 'badge-unready')
      var open = !!state.expandedHistory[h.id]
      var details = ''
      if (open) {
        var samples = (h.sample_items || []).slice(0, 20).map(function (it) {
          return '<div>• [' + kindLabel(it.kind) + '] ' + esc(it.filename) + ' — ' + esc(it.status) +
            (it.error ? (' (' + esc(it.error) + ')') : '') + '</div>'
        }).join('')
        details = '<div class="history-details">' + (samples || '<span class="hint">无明细记录</span>') + '</div>'
      }

      return '<div class="item-card">' +
        '<div class="item-card-head">' +
          '<div>' +
            '<strong>' + esc(h.schedule_name || '批量重传') + '</strong> ' +
            '<span class="badge ' + stCls + '">' + esc(h.status) + '</span> ' +
            '<span class="badge badge-post-keep">' + (h.mode === 'direct' ? '直传' : '重置') + '</span>' +
          '</div>' +
          '<button type="button" class="btn btn-xs btn-secondary" onclick="App.toggleHistoryDetail(\'' + esc(h.id) + '\')">' + (open ? '收起' : '明细') + '</button>' +
        '</div>' +
        '<div class="item-card-meta">' +
          formatTime(h.ran_at) + ' · 总 ' + (h.total || 0) + ' · 成功 ' + (h.success || 0) +
          ' · 失败 ' + (h.failed || 0) + ' · 跳过 ' + (h.skipped || 0) +
          ' · ' + formatSize(h.uploaded_bytes || 0) + ' · ' + (h.elapsed_ms || 0) + ' ms' +
        '</div>' +
        details +
      '</div>'
    }).join('')

    if (pageBar) {
      var show = state.historyTotal > state.historyLimit
      pageBar.style.display = show ? 'flex' : 'none'
      if (show) {
        document.getElementById('btn-hist-prev').disabled = state.historyOffset <= 0
        document.getElementById('btn-hist-next').disabled = state.historyOffset + state.historyLimit >= state.historyTotal
        document.getElementById('hist-page-info').textContent =
          (state.historyOffset + 1) + ' - ' + Math.min(state.historyTotal, state.historyOffset + state.historyLimit) + ' / ' + state.historyTotal
      }
    }
  }

  function toggleHistoryDetail(id) {
    state.expandedHistory[id] = !state.expandedHistory[id]
    renderHistory()
    resizePanel()
  }

  function historyPage(delta) {
    state.historyOffset = Math.max(0, state.historyOffset + delta * state.historyLimit)
    loadHistory()
  }

  function clearHistory() {
    return DriveCat.api('POST', '/reupload/history/clear', {}).then(function () {
      state.historyOffset = 0
      DriveCat.toast('已清空执行历史', 'success')
      return loadHistory()
    })
  }

  // ── 暴露全局 App ──
  window.App = {
    refresh: refresh,
    refreshWidget: refreshWidget,
    switchTab: switchTab,
    setKindFilter: setKindFilter,
    setStatusFilter: setStatusFilter,
    onFilterChange: onFilterChange,
    onSearchInput: onSearchInput,
    toggleAllTasks: toggleAllTasks,
    setMode: setMode,
    setWidgetMode: setWidgetMode,
    runPreflight: runPreflight,
    selectReadyOnly: selectReadyOnly,
    openExecuteConfirm: openExecuteConfirm,
    closeConfirmModal: closeConfirmModal,
    confirmExecute: confirmExecute,
    retryFailed: retryFailed,
    cancelExecute: cancelExecute,
    hideProgressPanel: hideProgressPanel,
    runWidgetPreflight: runWidgetPreflight,
    requestWidgetReupload: requestWidgetReupload,
    cancelWidgetConfirm: cancelWidgetConfirm,
    executeWidgetReupload: executeWidgetReupload,
    openScheduleModal: openScheduleModal,
    closeScheduleModal: closeScheduleModal,
    onScheduleTypeChange: onScheduleTypeChange,
    saveSchedule: saveSchedule,
    toggleSchedule: toggleSchedule,
    runScheduleNow: runScheduleNow,
    deleteSchedule: deleteSchedule,
    loadHistory: loadHistory,
    toggleHistoryDetail: toggleHistoryDetail,
    historyPage: historyPage,
    clearHistory: clearHistory,
  }
})()
