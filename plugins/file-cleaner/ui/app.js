/**
 * 网盘文件自动清理插件 — 前端交互逻辑
 *
 * 入口模式：
 *   1. 独立入口 → Step 1 选择网盘与清理目录
 *   2. 右键目录入口 → 自动定位选中目录，直接进入 Step 2 配规则
 */
;(function () {
  'use strict'

  var VIDEO_EXTS = [
    'mp4', 'mkv', 'avi', 'mov', 'wmv', 'flv', 'webm', 'm4v',
    'ts', 'm2ts', 'mts', 'rmvb', 'rm', 'mpg', 'mpeg', 'vob', '3gp', 'iso',
  ]
  var SUBTITLE_EXTS = ['srt', 'ass', 'ssa', 'sub', 'idx', 'sup', 'vtt', 'lrc']
  var IMAGE_EXTS = ['jpg', 'jpeg', 'png', 'gif', 'webp', 'bmp', 'tiff', 'tif', 'ico', 'svg', 'heic']
  var JUNK_EXTS = IMAGE_EXTS.concat([
    'nfo', 'txt', 'url', 'lnk', 'html', 'htm', 'xml', 'json',
    'torrent', 'md', 'log', 'sfv', 'md5', 'sha1', 'db', 'ini', 'rtf',
  ])

  function defaultRules() {
    return {
      mode: 'keep_only',
      keep_extensions: VIDEO_EXTS.slice(),
      exempt_extensions: [],
      delete_extensions: [],
      delete_no_extension: false,
      min_keep_size_bytes: 0,
      max_keep_size_bytes: 0,
      delete_smaller_than_bytes: 0,
      delete_larger_than_bytes: 0,
      match_logic: 'any',
      protect_patterns: [],
      force_delete_patterns: [],
      recursive: true,
      max_depth: 20,
      delete_empty_dirs: false,
    }
  }

  var DEFAULT_PRESETS = [
    {
      id: 'video_only',
      name: '仅保留视频',
      description: '保留所有常见视频文件，清理图片、NFO、字幕、文本等其他文件',
      rules: defaultRules(),
    },
    {
      id: 'video_and_subtitles',
      name: '保留视频 + 字幕',
      description: '保留视频及字幕（字幕豁免体积限制），清理图片与 NFO 杂项',
      rules: Object.assign(defaultRules(), { exempt_extensions: SUBTITLE_EXTS.slice() }),
    },
    {
      id: 'video_min_50mb',
      name: '仅保留 ≥50MB 视频',
      description: '过滤小于 50MB 的广告/试看小视频及杂项，并清理空子目录',
      rules: Object.assign(defaultRules(), {
        min_keep_size_bytes: 50 * 1024 * 1024,
        delete_empty_dirs: true,
      }),
    },
    {
      id: 'delete_junk',
      name: '仅清理常见杂项',
      description: '黑名单模式：删除图片、NFO、文本等，保留视频与未知文件',
      rules: Object.assign(defaultRules(), {
        mode: 'delete_matched',
        delete_extensions: JUNK_EXTS.slice(),
        exempt_extensions: VIDEO_EXTS.concat(SUBTITLE_EXTS),
      }),
    },
  ]

  var state = {
    mode: 'standalone',
    activeTab: 'manual',
    currentStep: 1,
    drives: [],
    driveId: 0,
    driveName: '',
    parentId: '0',
    breadcrumb: [{ id: '0', name: '根目录' }],
    files: [],
    checkedDirs: [],
    contextTargetDirs: [],
    presets: DEFAULT_PRESETS.slice(),
    activePresetId: 'video_only',
    rules: defaultRules(),
    templates: [],
    currentTemplate: null,
    // Step 3 scan & execute
    scanning: false,
    scanAbort: null,
    scanSummary: null,
    matchedFiles: [],
    keptSamples: [],
    emptyDirs: [],
    extensionStats: {},
    scanErrors: [],
    selectedDeleteIds: {},
    previewView: 'matched',
    extFilter: '',
    executing: false,
    retryItems: null,
    // Tasks & History
    tasks: [],
    historyItems: [],
    historyTotal: 0,
    historyOffset: 0,
    historyLimit: 20,
    // Task modal browser state
    editingTaskId: null,
    editingTaskRules: null,
    taskModalDriveId: 0,
    taskModalParentId: '0',
    taskModalBreadcrumb: [{ id: '0', name: '根目录' }],
    taskModalFiles: [],
    taskModalCheckedDirs: [],
  }

  // ── Init ──

  DriveCat.onInit(function (ctx) {
    state.driveId = ctx.drive_id || 0
    state.parentId = ctx.parent_id || '0'

    renderPresets()
    applyRulesToForm(state.rules)

    var selectedList = Array.isArray(ctx.selected_files) ? ctx.selected_files : []
    var selectedDirs = selectedList.filter(function (f) { return f && f.is_dir })
    var selected = ctx.selected_file

    if (selectedDirs.length > 0) {
      state.mode = 'contextmenu'
      state.parentId = selectedDirs[0].id
      state.contextTargetDirs = selectedDirs.map(function (d) {
        return { id: d.id, name: d.name || d.id, path: '/' + (d.name || d.id) }
      })
      loadDrives(true)
      goStep(2)
    } else if (selected && selected.is_dir) {
      state.mode = 'contextmenu'
      state.parentId = selected.id
      state.contextTargetDirs = [
        { id: selected.id, name: selected.name || selected.id, path: '/' + (selected.name || selected.id) },
      ]
      loadDrives(true)
      goStep(2)
    } else if (selected || selectedList.length > 0) {
      state.mode = 'contextmenu'
      state.contextTargetDirs = [
        {
          id: state.parentId,
          name: state.parentId === '0' ? '根目录' : state.parentId,
          path: state.parentId === '0' ? '/' : '/' + state.parentId,
        },
      ]
      loadDrives(true)
      goStep(2)
    } else {
      state.mode = 'standalone'
      loadDrives(false)
    }

    loadPresets()
    loadTemplates()
    resizePanel()
  })

  // ══════════════════════════════════
  //  Tabs & Steps Navigation
  // ══════════════════════════════════

  function switchTab(tab) {
    state.activeTab = tab
    document.querySelectorAll('.tab-btn').forEach(function (btn) {
      btn.classList.toggle('active', btn.getAttribute('data-tab') === tab)
    })
    document.querySelectorAll('.tab-panel').forEach(function (panel) {
      panel.classList.toggle('active', panel.id === 'tab-' + tab)
    })
    if (tab === 'tasks') loadTasks()
    if (tab === 'history') loadHistory()
    resizePanel()
  }

  function onStepBarClick(n) {
    if (state.executing || state.scanning) return
    if (n < state.currentStep) goStep(n)
    else if (n === 2 && state.currentStep === 1) goStep(2)
    else if (n === 3 && state.currentStep === 2) goStep(3)
  }

  function getActiveTargets() {
    if (state.mode === 'contextmenu' && state.contextTargetDirs.length > 0 && state.checkedDirs.length === 0) {
      return state.contextTargetDirs.slice()
    }
    if (state.checkedDirs.length > 0) {
      return state.checkedDirs.slice()
    }
    var currentPath = buildCurrentPath()
    var last = state.breadcrumb[state.breadcrumb.length - 1]
    return [{
      id: state.parentId || '0',
      name: last ? last.name : '根目录',
      path: currentPath,
    }]
  }

  function buildCurrentPath() {
    if (!state.breadcrumb || state.breadcrumb.length <= 1) return '/'
    return '/' + state.breadcrumb.slice(1).map(function (c) { return c.name }).join('/')
  }

  function goStep(n) {
    if (n === 2 && state.currentStep === 1) {
      if (!state.driveId) {
        DriveCat.toast('请先选择网盘', 'warning')
        return
      }
    }
    if (n === 3) {
      syncRulesFromForm()
      if (state.rules.mode === 'keep_only' && state.rules.keep_extensions.length === 0 && state.rules.exempt_extensions.length === 0 && state.rules.protect_patterns.length === 0) {
        DriveCat.toast('白名单模式下请至少配置一种保留扩展名', 'warning')
        return
      }
    }

    state.currentStep = n
    document.querySelectorAll('.step-panel').forEach(function (el) {
      el.classList.toggle('active', el.id === 'step-' + n)
    })
    document.querySelectorAll('.steps-bar .step').forEach(function (el) {
      var s = parseInt(el.getAttribute('data-step'), 10)
      el.classList.remove('active', 'done')
      if (s === n) el.classList.add('active')
      else if (s < n) el.classList.add('done')
    })

    if (n === 2) {
      updateScopeHint('step2-scope')
    }
    if (n === 3) {
      updateScopeHint('step3-scope')
      resetRunUI()
      startScan()
    }
    resizePanel()
  }

  function updateScopeHint(elementId) {
    var el = document.getElementById(elementId)
    if (!el) return
    var targets = getActiveTargets()
    var paths = targets.map(function (t) { return t.path }).join('、')
    var prefix = state.driveName ? state.driveName + ' · ' : ''
    el.textContent = '目标：' + prefix + paths + (state.rules.recursive ? '（递归子目录）' : '（仅当前目录）')
  }

  // ══════════════════════════════════
  //  Step 1: Drive & Directory Browser
  // ══════════════════════════════════

  function loadDrives(skipBrowse) {
    DriveCat.api('GET', '/cleaner/drives').then(function (res) {
      state.drives = res.drives || []
      var sel = document.getElementById('drive-select')
      sel.innerHTML = '<option value="">— 请选择网盘 —</option>'
      state.drives.forEach(function (d) {
        var opt = document.createElement('option')
        opt.value = d.id
        opt.textContent = d.name + ' (' + d.drive_type + ')'
        if (d.id === state.driveId) {
          opt.selected = true
          state.driveName = d.name
        }
        sel.appendChild(opt)
      })
      sel.onchange = function () {
        state.driveId = parseInt(this.value, 10) || 0
        var matched = state.drives.find(function (d) { return d.id === state.driveId })
        state.driveName = matched ? matched.name : ''
        state.parentId = '0'
        state.breadcrumb = [{ id: '0', name: '根目录' }]
        state.checkedDirs = []
        state.contextTargetDirs = []
        state.mode = 'standalone'
        if (state.driveId) browseFiles()
        else renderFileList([])
        updateSelectionInfo()
      }
      if (!skipBrowse && state.driveId) browseFiles()
    }).catch(function () {
      document.getElementById('drive-select').innerHTML = '<option value="">— 网盘列表加载失败 —</option>'
      DriveCat.toast('网盘列表加载失败', 'error')
    })
  }

  function browseFiles() {
    if (!state.driveId) return
    DriveCat.api('GET', '/cleaner/files?drive_config_id=' + state.driveId + '&parent_id=' + encodeURIComponent(state.parentId))
      .then(function (data) {
        state.files = data.files || []
        renderFileList(state.files)
        renderBreadcrumb()
        updateSelectionInfo()
        resizePanel()
      })
      .catch(function () {
        renderFileList([])
        DriveCat.toast('目录加载失败', 'error')
      })
  }

  function renderFileList(files) {
    var container = document.getElementById('file-list')
    if (!files || files.length === 0) {
      container.innerHTML = '<div class="status-msg">空目录</div>'
      return
    }
    var sorted = files.slice().sort(function (a, b) {
      if (a.is_dir && !b.is_dir) return -1
      if (!a.is_dir && b.is_dir) return 1
      return a.name.localeCompare(b.name)
    })

    var basePath = buildCurrentPath()
    var html = ''
    sorted.forEach(function (f) {
      if (f.is_dir) {
        var checked = state.checkedDirs.some(function (d) { return d.id === f.id })
        var dirPath = basePath === '/' ? '/' + f.name : basePath + '/' + f.name
        html += '<div class="file-item' + (checked ? ' selected' : '') + '" data-id="' + esc(f.id) + '" data-dir="true" data-name="' + esc(f.name) + '" data-path="' + esc(dirPath) + '">'
        html += '<input type="checkbox" class="file-check"' + (checked ? ' checked' : '') + '>'
        html += '<span class="file-icon">📁</span>'
        html += '<span class="file-name">' + esc(f.name) + '</span>'
        html += '<span class="file-size">目录</span>'
        html += '</div>'
      } else {
        html += '<div class="file-item is-file-ref" data-id="' + esc(f.id) + '" data-dir="false">'
        html += '<span class="file-icon">📄</span>'
        html += '<span class="file-name">' + esc(f.name) + '</span>'
        html += '<span class="file-size">' + esc(formatSize(f.size)) + '</span>'
        html += '</div>'
      }
    })
    container.innerHTML = html

    container.querySelectorAll('.file-item[data-dir="true"]').forEach(function (el) {
      el.addEventListener('click', function (e) {
        var id = el.getAttribute('data-id')
        var name = el.getAttribute('data-name')
        var path = el.getAttribute('data-path')
        var clickedCheckbox = (e.target.tagName === 'INPUT' && e.target.type === 'checkbox')
        if (!clickedCheckbox) {
          state.parentId = id
          state.breadcrumb.push({ id: id, name: name })
          state.checkedDirs = []
          browseFiles()
        } else {
          e.stopPropagation()
          var idx = state.checkedDirs.findIndex(function (d) { return d.id === id })
          if (idx >= 0) state.checkedDirs.splice(idx, 1)
          else state.checkedDirs.push({ id: id, name: name, path: path })
          renderFileList(state.files)
          updateSelectionInfo()
        }
      })
    })
  }

  function renderBreadcrumb() {
    var container = document.getElementById('breadcrumb')
    var html = ''
    state.breadcrumb.forEach(function (c, i) {
      if (i > 0) html += '<span class="sep">/</span>'
      html += '<span class="crumb" data-idx="' + i + '" data-id="' + esc(c.id) + '">' + esc(c.name) + '</span>'
    })
    container.innerHTML = html
    container.querySelectorAll('.crumb').forEach(function (el) {
      el.addEventListener('click', function () {
        var idx = parseInt(el.getAttribute('data-idx'), 10)
        state.parentId = el.getAttribute('data-id')
        state.breadcrumb = state.breadcrumb.slice(0, idx + 1)
        state.checkedDirs = []
        browseFiles()
      })
    })
  }

  function updateSelectionInfo() {
    var infoEl = document.getElementById('selection-info')
    var textEl = document.getElementById('selection-text')
    var warnEl = document.getElementById('root-warning')
    if (state.checkedDirs.length > 0) {
      infoEl.style.display = 'flex'
      textEl.textContent = '已勾选 ' + state.checkedDirs.length + ' 个目录：' + state.checkedDirs.map(function (d) { return d.path }).join('、')
      warnEl.style.display = 'none'
    } else {
      infoEl.style.display = 'none'
      warnEl.style.display = (state.driveId && state.parentId === '0') ? 'block' : 'none'
    }
  }

  function clearSelection() {
    state.checkedDirs = []
    renderFileList(state.files)
    updateSelectionInfo()
  }

  // ══════════════════════════════════
  //  Step 2: Presets, Rules & Templates
  // ══════════════════════════════════

  function loadPresets() {
    DriveCat.api('GET', '/cleaner/presets').then(function (res) {
      if (res && res.presets && res.presets.length > 0) {
        state.presets = res.presets
        renderPresets()
      }
    }).catch(function () { /* keep built-in fallback */ })
  }

  function renderPresets() {
    var bar = document.getElementById('presets-bar')
    if (!bar) return
    var html = ''
    state.presets.forEach(function (p) {
      var active = p.id === state.activePresetId ? ' active' : ''
      html += '<button type="button" class="preset-btn' + active + '" data-preset="' + esc(p.id) + '" title="' + esc(p.description || '') + '">' + esc(p.name) + '</button>'
    })
    bar.innerHTML = html
    bar.querySelectorAll('.preset-btn').forEach(function (btn) {
      btn.addEventListener('click', function () {
        applyPreset(btn.getAttribute('data-preset'))
      })
    })
  }

  function applyPreset(presetId) {
    var preset = state.presets.find(function (p) { return p.id === presetId })
    if (!preset) return
    state.activePresetId = presetId
    state.rules = JSON.parse(JSON.stringify(preset.rules))
    applyRulesToForm(state.rules)
    renderPresets()
    DriveCat.toast('已应用预设：' + preset.name, 'info')
  }

  function setRuleMode(mode) {
    state.rules.mode = mode
    state.activePresetId = ''
    document.querySelectorAll('.mode-card').forEach(function (card) {
      card.classList.toggle('active', card.getAttribute('data-mode') === mode)
    })
    document.getElementById('keep-mode-fields').style.display = mode === 'keep_only' ? '' : 'none'
    document.getElementById('delete-mode-fields').style.display = mode === 'delete_matched' ? '' : 'none'
    renderPresets()
    resizePanel()
  }

  function parseListInput(raw, stripDot) {
    if (!raw) return []
    var parts = String(raw).replace(/\r/g, '\n').replace(/\n/g, ',').replace(/\s+/g, ',').split(',')
    var seen = {}
    var out = []
    parts.forEach(function (item) {
      var s = item.trim()
      if (stripDot) s = s.replace(/^\.+/, '').toLowerCase()
      if (!s || seen[s]) return
      seen[s] = true
      out.push(s)
    })
    return out
  }

  function appendTokens(inputId, tokens, stripDot) {
    var el = document.getElementById(inputId)
    var cur = parseListInput(el.value, stripDot)
    tokens.forEach(function (t) {
      var v = stripDot ? t.replace(/^\.+/, '').toLowerCase() : t
      if (cur.indexOf(v) < 0) cur.push(v)
    })
    el.value = cur.join(', ')
    state.activePresetId = ''
    renderPresets()
  }

  function clearInput(inputId) {
    document.getElementById(inputId).value = ''
    state.activePresetId = ''
    renderPresets()
  }

  function applyKeepVideoOnly() {
    document.getElementById('keep-extensions').value = VIDEO_EXTS.join(', ')
    state.activePresetId = ''
    renderPresets()
  }

  function appendKeepSubtitles() {
    appendTokens('keep-extensions', SUBTITLE_EXTS, true)
  }

  function fillExemptSubtitles(inputId) {
    appendTokens(inputId, SUBTITLE_EXTS, true)
  }

  function appendDeleteImages() {
    appendTokens('delete-extensions', IMAGE_EXTS, true)
  }

  function appendDeleteJunk() {
    appendTokens('delete-extensions', JUNK_EXTS, true)
  }

  function setSizePreset(prefix, val, unitBytes) {
    document.getElementById(prefix + '-val').value = String(val)
    document.getElementById(prefix + '-unit').value = String(unitBytes)
    state.activePresetId = ''
    renderPresets()
  }

  function readSizeBytes(prefix) {
    var val = parseFloat(document.getElementById(prefix + '-val').value)
    var unit = parseInt(document.getElementById(prefix + '-unit').value, 10) || 1048576
    if (isNaN(val) || val <= 0) return 0
    return Math.round(val * unit)
  }

  function writeSizeBytes(prefix, bytes) {
    var valEl = document.getElementById(prefix + '-val')
    var unitEl = document.getElementById(prefix + '-unit')
    if (!bytes || bytes <= 0) {
      valEl.value = '0'
      unitEl.value = '1048576'
      return
    }
    if (bytes % 1073741824 === 0) {
      valEl.value = String(bytes / 1073741824)
      unitEl.value = '1073741824'
    } else if (bytes % 1048576 === 0) {
      valEl.value = String(bytes / 1048576)
      unitEl.value = '1048576'
    } else {
      valEl.value = String(Math.round(bytes / 1024))
      unitEl.value = '1024'
    }
  }

  function syncRulesFromForm() {
    var mode = state.rules.mode || 'keep_only'
    var exemptId = mode === 'keep_only' ? 'exempt-extensions-keep' : 'exempt-extensions-del'
    state.rules = {
      mode: mode,
      keep_extensions: parseListInput(document.getElementById('keep-extensions').value, true),
      exempt_extensions: parseListInput(document.getElementById(exemptId).value, true),
      delete_extensions: parseListInput(document.getElementById('delete-extensions').value, true),
      delete_no_extension: document.getElementById('delete-no-extension').checked,
      min_keep_size_bytes: readSizeBytes('min-keep-size'),
      max_keep_size_bytes: readSizeBytes('max-keep-size'),
      delete_smaller_than_bytes: readSizeBytes('del-smaller'),
      delete_larger_than_bytes: readSizeBytes('del-larger'),
      match_logic: document.getElementById('match-logic').value || 'any',
      protect_patterns: parseListInput(document.getElementById('protect-patterns').value, false),
      force_delete_patterns: parseListInput(document.getElementById('force-delete-patterns').value, false),
      recursive: document.getElementById('rule-recursive').checked,
      max_depth: Math.max(0, parseInt(document.getElementById('max-depth').value, 10) || 20),
      delete_empty_dirs: document.getElementById('rule-delete-empty-dirs').checked,
    }
    return state.rules
  }

  function applyRulesToForm(r) {
    var mode = r.mode || 'keep_only'
    document.getElementById('keep-extensions').value = (r.keep_extensions || []).join(', ')
    document.getElementById('exempt-extensions-keep').value = (r.exempt_extensions || []).join(', ')
    document.getElementById('exempt-extensions-del').value = (r.exempt_extensions || []).join(', ')
    document.getElementById('delete-extensions').value = (r.delete_extensions || []).join(', ')
    document.getElementById('delete-no-extension').checked = !!r.delete_no_extension
    writeSizeBytes('min-keep-size', r.min_keep_size_bytes || 0)
    writeSizeBytes('max-keep-size', r.max_keep_size_bytes || 0)
    writeSizeBytes('del-smaller', r.delete_smaller_than_bytes || 0)
    writeSizeBytes('del-larger', r.delete_larger_than_bytes || 0)
    document.getElementById('match-logic').value = r.match_logic || 'any'
    document.getElementById('protect-patterns').value = (r.protect_patterns || []).join(', ')
    document.getElementById('force-delete-patterns').value = (r.force_delete_patterns || []).join(', ')
    document.getElementById('rule-recursive').checked = r.recursive !== false
    document.getElementById('max-depth').value = String(r.max_depth !== undefined ? r.max_depth : 20)
    document.getElementById('rule-delete-empty-dirs').checked = !!r.delete_empty_dirs
    setRuleMode(mode)
  }

  // ── Templates CRUD ──

  var templatesReq = 0
  var loadSeq = 0

  function loadTemplates() {
    var req = ++templatesReq
    DriveCat.api('GET', '/cleaner/templates').then(function (res) {
      if (req !== templatesReq) return
      state.templates = res.templates || []
      renderTemplateSelect()
    }).catch(function () { /* ignore */ })
  }

  function syncTemplates(list) {
    state.templates = list
    renderTemplateSelect()
    loadTemplates()
  }

  function renderTemplateSelect() {
    var sel = document.getElementById('template-select')
    sel.innerHTML = '<option value="">— 选择规则模板 —</option>'
    var currentIdx = -1
    state.templates.forEach(function (t, i) {
      var opt = document.createElement('option')
      opt.value = i
      opt.textContent = t.name
      sel.appendChild(opt)
      if (t.name === state.currentTemplate) currentIdx = i
    })
    if (currentIdx < 0) state.currentTemplate = null
    sel.value = currentIdx < 0 ? '' : String(currentIdx)
    renderCurrentTemplate()
  }

  function renderCurrentTemplate() {
    var label = document.getElementById('template-current')
    var name = state.currentTemplate
    label.textContent = name ? '当前模板：' + name : ''
    label.style.display = name ? '' : 'none'
    document.getElementById('btn-update-template').disabled = !name
  }

  function loadTemplate() {
    var sel = document.getElementById('template-select')
    var idx = parseInt(sel.value, 10)
    if (isNaN(idx) || !state.templates[idx]) {
      DriveCat.toast('请先选择一个模板', 'warning')
      return
    }
    state.rules = JSON.parse(JSON.stringify(state.templates[idx].rules))
    state.currentTemplate = state.templates[idx].name
    state.activePresetId = ''
    loadSeq++
    applyRulesToForm(state.rules)
    renderPresets()
    renderCurrentTemplate()
    DriveCat.toast('已加载模板: ' + state.currentTemplate, 'success')
  }

  function updateTemplate() {
    if (!state.currentTemplate) {
      DriveCat.toast('请先加载一个模板', 'warning')
      return
    }
    openModal('update', state.currentTemplate)
  }

  function saveTemplate() {
    openModal('save')
  }

  function deleteTemplate() {
    var sel = document.getElementById('template-select')
    var idx = parseInt(sel.value, 10)
    if (isNaN(idx) || !state.templates[idx]) {
      DriveCat.toast('请先选择一个模板', 'warning')
      return
    }
    openModal('delete', state.templates[idx].name)
  }

  function putTemplate(name, okPrefix) {
    var seq = loadSeq
    var rules = JSON.parse(JSON.stringify(syncRulesFromForm()))
    DriveCat.api('POST', '/cleaner/templates', { name: name, rules: rules })
      .then(function () {
        if (seq === loadSeq) state.currentTemplate = name
        DriveCat.toast(okPrefix + name, 'success')
        var list = state.templates.filter(function (t) { return t.name !== name })
        list.push({ name: name, rules: rules })
        syncTemplates(list)
      })
      .catch(function () {
        DriveCat.toast('保存模板失败', 'error')
      })
  }

  // ══════════════════════════════════
  //  Step 3: SSE Scan & Execute
  // ══════════════════════════════════

  function readSseStream(path, body, handlers, signal) {
    // 统一走 DriveCat.fetch：令牌过期时自动向宿主续期并重试
    return DriveCat.fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal: signal,
    }).then(function (response) {
      if (response.status === 401) {
        throw new Error('登录已失效，请关闭后重新打开本插件页面')
      }
      if (!response.ok) {
        return response.text().then(function (text) {
          throw new Error('HTTP ' + response.status + ': ' + (text || response.statusText))
        })
      }
      var reader = response.body.getReader()
      var decoder = new TextDecoder()
      var buffer = ''
      var stopped = false

      function pump() {
        return reader.read().then(function (res) {
          if (res.done) {
            if (!stopped && handlers.onEof) handlers.onEof()
            return
          }
          buffer += decoder.decode(res.value, { stream: true })
          var lines = buffer.split('\n')
          buffer = lines.pop()
          lines.forEach(function (line) {
            line = line.trim()
            if (!line.startsWith('data: ')) return
            var payload = line.slice(6)
            if (payload === '[DONE]') {
              stopped = true
              if (handlers.onDone) handlers.onDone()
              return
            }
            try {
              var ev = JSON.parse(payload)
              if (handlers.onEvent) handlers.onEvent(ev)
            } catch (err) { /* ignore */ }
          })
          if (!stopped) return pump()
        })
      }
      return pump()
    })
  }

  function startScan() {
    if (state.scanAbort) {
      try { state.scanAbort.abort() } catch (e) {}
    }
    state.scanAbort = typeof AbortController !== 'undefined' ? new AbortController() : null
    state.scanning = true
    state.scanSummary = null
    state.matchedFiles = []
    state.keptSamples = []
    state.emptyDirs = []
    state.extensionStats = {}
    state.scanErrors = []
    state.selectedDeleteIds = {}
    state.extFilter = ''
    state.previewView = 'matched'

    document.getElementById('scan-status-text').textContent = '正在扫描目录...'
    document.getElementById('btn-execute').disabled = true
    document.getElementById('preview-list-area').innerHTML = '<div class="status-msg">正在递归扫描文件...</div>'
    updateSummaryCards()
    renderExtFilterBar()

    var rules = syncRulesFromForm()
    var body = {
      drive_config_id: state.driveId,
      targets: getActiveTargets(),
      rules: rules,
      scan_concurrency: Math.max(1, parseInt(document.getElementById('scan-concurrency').value, 10) || 3),
      scan_pause_ms: Math.max(0, parseInt(document.getElementById('scan-pause-ms').value, 10) || 150),
    }

    readSseStream(
      '/cleaner/scan-stream',
      body,
      {
        onEvent: function (ev) {
          if (ev.type === 'scanning') {
            document.getElementById('scan-status-text').textContent =
              '已扫描 ' + ev.scanned_dirs + ' 个目录 / ' + ev.scanned_files + ' 个文件，命中 ' +
              ev.matched_files + ' 个（' + formatSize(ev.matched_bytes) + '） · ' + (ev.current_path || '')
          } else if (ev.type === 'result') {
            state.scanning = false
            state.scanSummary = ev.summary || {}
            state.matchedFiles = ev.matched_files || []
            state.keptSamples = ev.kept_samples || []
            state.emptyDirs = ev.empty_dirs || []
            state.extensionStats = ev.extension_stats || {}
            state.scanErrors = ev.scan_errors || []
            state.selectedDeleteIds = {}
            state.matchedFiles.forEach(function (f) { state.selectedDeleteIds[f.id] = true })

            var truncTip = ev.truncated ? '（已达单次扫描上限，结果已截断）' : ''
            document.getElementById('scan-status-text').textContent =
              '扫描完成：共 ' + (state.scanSummary.scanned_dirs || 0) + ' 个目录、' +
              (state.scanSummary.scanned_files || 0) + ' 个文件，耗时 ' +
              formatElapsed(state.scanSummary.elapsed_ms || 0) + truncTip
            updateSummaryCards()
            renderExtFilterBar()
            setPreviewView('matched')
            updateExecuteButtonState()
            resizePanel()
          }
        },
        onEof: function () {
          state.scanning = false
        },
      },
      state.scanAbort ? state.scanAbort.signal : undefined
    ).catch(function (err) {
      if (err && err.name === 'AbortError') return
      state.scanning = false
      document.getElementById('scan-status-text').textContent = '扫描失败：' + (err ? err.message : '未知错误')
      document.getElementById('preview-list-area').innerHTML = '<div class="status-msg">扫描失败，请重试</div>'
      DriveCat.toast('扫描失败: ' + (err ? err.message : ''), 'error')
    })
  }

  function getSelectedMatchedFiles() {
    return state.matchedFiles.filter(function (f) { return !!state.selectedDeleteIds[f.id] })
  }

  function updateSummaryCards() {
    var s = state.scanSummary || {}
    var selected = getSelectedMatchedFiles()
    var selectedBytes = selected.reduce(function (acc, f) { return acc + (f.size || 0) }, 0)
    document.getElementById('stat-scanned').textContent = String(s.scanned_files || 0)
    document.getElementById('stat-kept').textContent = String(s.kept_files_count || 0) + ' (' + formatSize(s.kept_bytes || 0) + ')'
    document.getElementById('stat-matched').textContent = String(selected.length) + ' (' + formatSize(selectedBytes) + ')'
    document.getElementById('stat-empty-dirs').textContent = state.rules.delete_empty_dirs ? String(state.emptyDirs.length) : '未启用'
  }

  function renderExtFilterBar() {
    var bar = document.getElementById('ext-filter-bar')
    var keys = Object.keys(state.extensionStats || {})
    if (keys.length === 0) {
      bar.innerHTML = ''
      return
    }
    var html = '<button type="button" class="chip-btn' + (state.extFilter === '' ? ' active' : '') + '" data-ext="">全部 (' + state.matchedFiles.length + ')</button>'
    keys.forEach(function (k) {
      var st = state.extensionStats[k]
      var label = (k === '(无扩展名)' ? k : '.' + k) + ' (' + st.count + ' · ' + formatSize(st.bytes) + ')'
      html += '<button type="button" class="chip-btn' + (state.extFilter === k ? ' active' : '') + '" data-ext="' + esc(k) + '">' + esc(label) + '</button>'
    })
    bar.innerHTML = html
    bar.querySelectorAll('.chip-btn').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.extFilter = btn.getAttribute('data-ext')
        renderExtFilterBar()
        renderPreviewList()
      })
    })
  }

  function setPreviewView(view) {
    state.previewView = view
    document.querySelectorAll('#preview-view-tabs .view-tab').forEach(function (btn) {
      btn.classList.toggle('active', btn.getAttribute('data-view') === view)
    })
    document.getElementById('btn-toggle-select-all').style.display = view === 'matched' ? '' : 'none'
    renderPreviewList()
  }

  function getFilteredMatchedFiles() {
    var kw = (document.getElementById('preview-search').value || '').trim().toLowerCase()
    return state.matchedFiles.filter(function (f) {
      if (state.extFilter) {
        var fExt = f.extension || '(无扩展名)'
        if (fExt !== state.extFilter) return false
      }
      if (kw) {
        if (f.name.toLowerCase().indexOf(kw) < 0 && f.path.toLowerCase().indexOf(kw) < 0) return false
      }
      return true
    })
  }

  function renderPreviewList() {
    var area = document.getElementById('preview-list-area')
    var kw = (document.getElementById('preview-search').value || '').trim().toLowerCase()
    var html = ''

    if (state.previewView === 'matched') {
      var items = getFilteredMatchedFiles()
      if (items.length === 0) {
        area.innerHTML = '<div class="status-msg">没有命中待删除的文件</div>'
        return
      }
      items.slice(0, 500).forEach(function (f) {
        var checked = !!state.selectedDeleteIds[f.id]
        html += '<div class="preview-item">'
        html += '<input type="checkbox" class="match-check" data-fid="' + esc(f.id) + '"' + (checked ? ' checked' : '') + '>'
        html += '<div class="preview-main"><div class="preview-title">' + esc(f.name) + '</div><div class="preview-sub">' + esc(f.path) + '</div></div>'
        html += '<div class="preview-meta"><div>' + esc(formatSize(f.size)) + '</div><div class="preview-reason">' + esc(f.reason) + '</div></div>'
        html += '</div>'
      })
      if (items.length > 500) {
        html += '<div class="status-msg">当前筛选共 ' + items.length + ' 项，仅预览前 500 项（执行时将清理全部已勾选项）</div>'
      }
      area.innerHTML = html
      area.querySelectorAll('.match-check').forEach(function (cb) {
        cb.addEventListener('change', function () {
          var fid = cb.getAttribute('data-fid')
          if (cb.checked) state.selectedDeleteIds[fid] = true
          else delete state.selectedDeleteIds[fid]
          updateSummaryCards()
          updateExecuteButtonState()
        })
      })
      return
    }

    if (state.previewView === 'kept') {
      var kept = state.keptSamples.filter(function (f) {
        return !kw || f.name.toLowerCase().indexOf(kw) >= 0 || f.path.toLowerCase().indexOf(kw) >= 0
      })
      if (kept.length === 0) {
        area.innerHTML = '<div class="status-msg">无保留文件样本</div>'
        return
      }
      kept.forEach(function (f) {
        html += '<div class="preview-item">'
        html += '<div class="preview-main"><div class="preview-title">' + esc(f.name) + '</div><div class="preview-sub">' + esc(f.path) + '</div></div>'
        html += '<div class="preview-meta"><div>' + esc(formatSize(f.size)) + '</div><div class="preview-reason ok">' + esc(f.reason) + '</div></div>'
        html += '</div>'
      })
      area.innerHTML = html
      return
    }

    if (state.previewView === 'dirs') {
      if (state.emptyDirs.length === 0) {
        area.innerHTML = '<div class="status-msg">无可清理的空子目录</div>'
        return
      }
      state.emptyDirs.forEach(function (d) {
        html += '<div class="preview-item">'
        html += '<div class="preview-main"><div class="preview-title">📁 ' + esc(d.name) + '</div><div class="preview-sub">' + esc(d.path) + '</div></div>'
        html += '<div class="preview-meta"><div>深度 ' + d.depth + '</div></div>'
        html += '</div>'
      })
      area.innerHTML = html
      return
    }

    if (state.scanErrors.length === 0) {
      area.innerHTML = '<div class="status-msg">扫描过程无异常</div>'
      return
    }
    state.scanErrors.forEach(function (err) {
      html += '<div class="preview-item">'
      html += '<div class="preview-main"><div class="preview-title">' + esc(err.path || err.dir_id) + '</div><div class="preview-sub">' + esc(err.error) + '</div></div>'
      html += '</div>'
    })
    area.innerHTML = html
  }

  function toggleSelectAllMatched() {
    var items = getFilteredMatchedFiles()
    if (items.length === 0) return
    var allChecked = items.every(function (f) { return !!state.selectedDeleteIds[f.id] })
    items.forEach(function (f) {
      if (allChecked) delete state.selectedDeleteIds[f.id]
      else state.selectedDeleteIds[f.id] = true
    })
    renderPreviewList()
    updateSummaryCards()
    updateExecuteButtonState()
  }

  function updateExecuteButtonState() {
    var btn = document.getElementById('btn-execute')
    if (state.executing) return
    var hasFiles = getSelectedMatchedFiles().length > 0
    var hasDirs = state.rules.delete_empty_dirs && state.emptyDirs.length > 0
    btn.disabled = !(hasFiles || hasDirs)
  }

  function confirmExecute() {
    if (state.executing) return
    if (state.retryItems && state.retryItems.length > 0) {
      doExecute(state.retryItems, [])
      return
    }
    var selected = getSelectedMatchedFiles()
    var dirCount = state.rules.delete_empty_dirs ? state.emptyDirs.length : 0
    if (selected.length === 0 && dirCount === 0) {
      DriveCat.toast('没有需要清理的文件或空目录', 'warning')
      return
    }
    var totalBytes = selected.reduce(function (acc, f) { return acc + (f.size || 0) }, 0)
    var msg = '即将从网盘永久删除 ' + selected.length + ' 个文件（释放 ' + formatSize(totalBytes) + '）'
    if (dirCount > 0) msg += '，并尝试清理 ' + dirCount + ' 个空子目录'
    msg += '。删除操作不可撤销，确定继续？'
    openModal('confirm_execute', msg)
  }

  function doExecute(overrideFiles, overrideDirs) {
    if (state.executing) return
    var itemsToRun = overrideFiles || getSelectedMatchedFiles()
    var dirsToRun = overrideDirs !== undefined ? overrideDirs : (state.rules.delete_empty_dirs ? state.emptyDirs : [])
    state.retryItems = null

    state.executing = true
    var concurrency = Math.max(1, parseInt(document.getElementById('exec-concurrency').value, 10) || 3)
    var pauseVal = parseInt(document.getElementById('exec-pause-ms').value, 10)
    var pauseMs = isNaN(pauseVal) || pauseVal < 0 ? 500 : pauseVal

    var btn = document.getElementById('btn-execute')
    btn.disabled = true
    btn.textContent = '清理执行中...'
    document.getElementById('btn-back-2').disabled = true
    document.getElementById('progress-section').style.display = 'block'
    document.getElementById('progress-log').innerHTML = ''
    document.getElementById('progress-fill').style.width = '0%'
    document.getElementById('progress-stats').textContent = '连接中...'
    document.getElementById('run-summary').style.display = 'none'

    var execStartTs = Date.now()
    var statsBase = '连接中...'
    var elapsedTimer = setInterval(function () {
      document.getElementById('progress-stats').textContent = statsBase + ' · ' + formatElapsed(Date.now() - execStartTs)
    }, 250)

    var total = 0
    var doneCount = 0
    var failedItems = []
    var finished = false

    function finishOnce(ev) {
      if (finished) return
      finished = true
      clearInterval(elapsedTimer)
      finishExecution(ev, failedItems, Date.now() - execStartTs)
    }

    var body = {
      drive_config_id: state.driveId,
      drive_name: state.driveName,
      targets: getActiveTargets(),
      items: itemsToRun.map(function (f) { return { id: f.id, name: f.name, path: f.path, size: f.size || 0 } }),
      empty_dirs: dirsToRun,
      delete_empty_dirs: !!state.rules.delete_empty_dirs && dirsToRun.length > 0,
      concurrency: concurrency,
      pause_ms: pauseMs,
    }

    readSseStream('/cleaner/execute', body, {
      onEvent: function (ev) {
        if (ev.type === 'start') {
          total = ev.total || 0
          statsBase = '0 / ' + total
        } else if (ev.type === 'progress') {
          doneCount++
          if (ev.status === 'failed' && ev.kind === 'file') {
            failedItems.push({ id: ev.file_id, name: ev.name, path: ev.path, size: ev.size || 0 })
          }
          var pct = total > 0 ? Math.round((doneCount / total) * 100) : 100
          document.getElementById('progress-fill').style.width = pct + '%'
          statsBase = doneCount + ' / ' + total + ' (' + pct + '%)'
          appendExecLog(ev)
        } else if (ev.type === 'done') {
          finishOnce(ev)
        }
      },
      onEof: function () {
        finishOnce({ deleted_files: 0, deleted_dirs: 0, failed: failedItems.length, skipped: 0, freed_bytes: 0 })
      },
    }).catch(function (err) {
      clearInterval(elapsedTimer)
      state.executing = false
      document.getElementById('btn-back-2').disabled = false
      btn.disabled = false
      btn.textContent = '🗑 确认执行清理'
      DriveCat.toast('清理执行失败: ' + (err ? err.message : ''), 'error')
    })
  }

  function appendExecLog(ev) {
    var log = document.getElementById('progress-log')
    var div = document.createElement('div')
    div.className = 'log-item'
    var label = (ev.kind === 'dir' ? '[目录] ' : '') + (ev.path || ev.name)
    var statusLabel = ev.status + (ev.error ? ' (' + ev.error + ')' : '')
    div.innerHTML = '<span class="log-path">' + esc(label) + '</span><span class="log-status ' + esc(ev.status) + '">' + esc(statusLabel) + '</span>'
    log.appendChild(div)
    log.scrollTop = log.scrollHeight
  }

  function finishExecution(ev, failedItems, fallbackMs) {
    state.executing = false
    document.getElementById('btn-back-2').disabled = false
    var btn = document.getElementById('btn-execute')
    var summaryEl = document.getElementById('run-summary')
    var elapsedMs = typeof ev.elapsed_ms === 'number' ? ev.elapsed_ms : fallbackMs
    var failed = ev.failed || 0
    var deletedFiles = ev.deleted_files || 0
    var deletedDirs = ev.deleted_dirs || 0
    var skipped = ev.skipped || 0
    var freed = ev.freed_bytes || 0

    if (failed > 0 && failedItems.length > 0) {
      state.retryItems = failedItems
      btn.disabled = false
      btn.textContent = '↺ 重试失败文件 (' + failedItems.length + ')'
      btn.classList.remove('btn-finished')
      summaryEl.className = 'run-summary warn'
      summaryEl.textContent = '⚠ 已删除 ' + deletedFiles + ' 个文件、' + deletedDirs + ' 个空目录（释放 ' + formatSize(freed) + '），失败 ' + failed + (skipped ? '，跳过 ' + skipped : '') + ' · 耗时 ' + formatElapsed(elapsedMs)
    } else if (failed > 0) {
      btn.disabled = false
      btn.textContent = '🗑 重新扫描后再试'
      summaryEl.className = 'run-summary warn'
      summaryEl.textContent = '⚠ 已删除 ' + deletedFiles + ' 个文件、' + deletedDirs + ' 个空目录，失败 ' + failed + ' · 耗时 ' + formatElapsed(elapsedMs)
    } else {
      btn.disabled = true
      btn.textContent = '✓ 清理已完成'
      btn.classList.add('btn-finished')
      summaryEl.className = 'run-summary ok'
      summaryEl.textContent = '✓ 清理完成：删除 ' + deletedFiles + ' 个文件、' + deletedDirs + ' 个空目录，释放 ' + formatSize(freed) + (skipped ? '，跳过 ' + skipped : '') + ' · 耗时 ' + formatElapsed(elapsedMs)
    }
    summaryEl.style.display = 'block'
    DriveCat.toast('清理完成：删除 ' + deletedFiles + ' 文件，释放 ' + formatSize(freed), failed > 0 ? 'warning' : 'success')
    resizePanel()
  }

  function resetRunUI() {
    state.executing = false
    state.retryItems = null
    var btn = document.getElementById('btn-execute')
    btn.disabled = true
    btn.textContent = '🗑 确认执行清理'
    btn.classList.remove('btn-finished')
    document.getElementById('btn-back-2').disabled = false
    document.getElementById('run-summary').style.display = 'none'
    document.getElementById('progress-section').style.display = 'none'
    document.getElementById('progress-log').innerHTML = ''
    document.getElementById('progress-fill').style.width = '0%'
    document.getElementById('progress-stats').textContent = '0 / 0'
  }

  // ══════════════════════════════════
  //  Modals
  // ══════════════════════════════════

  var modalMode = 'save'
  var modalTarget = ''

  var CONFIRM_MODALS = {
    delete: { title: '删除模板', btn: '删除', hint: function (n) { return '确定要删除模板「' + n + '」吗？' } },
    update: { title: '更新模板', btn: '覆盖', hint: function (n) { return '确定用当前规则覆盖模板「' + n + '」吗？' } },
    overwrite: { title: '模板已存在', btn: '覆盖', hint: function (n) { return '模板「' + n + '」已存在，是否覆盖？' } },
    confirm_execute: { title: '确认永久删除', btn: '立即删除', hint: function (n) { return n } },
    delete_task: { title: '删除定时任务', btn: '删除任务', hint: function (n) { return '确定要删除定时任务「' + n + '」吗？' } },
    clear_history: { title: '清空历史记录', btn: '清空', hint: function () { return '确定清空所有清理历史记录吗？此操作不影响网盘文件。' } },
  }

  function openModal(mode, target) {
    modalMode = mode
    modalTarget = target || ''
    var overlay = document.getElementById('modal-overlay')
    var input = document.getElementById('modal-input')
    var confirmBtn = document.getElementById('modal-confirm-btn')
    var conf = CONFIRM_MODALS[mode]
    if (conf) {
      document.getElementById('modal-title').textContent = conf.title
      document.getElementById('modal-hint').textContent = conf.hint(modalTarget)
      input.style.display = 'none'
      confirmBtn.textContent = conf.btn
      confirmBtn.classList.add('btn-danger')
    } else {
      document.getElementById('modal-title').textContent = '另存为模板'
      document.getElementById('modal-hint').textContent = '请输入新模板的名称：'
      input.style.display = ''
      input.value = ''
      confirmBtn.textContent = '保存'
      confirmBtn.classList.remove('btn-danger')
    }
    overlay.style.display = 'flex'
    if (conf) document.getElementById('modal-content').focus()
    else input.focus()
  }

  function closeModal() {
    document.getElementById('modal-overlay').style.display = 'none'
  }

  function confirmModal() {
    var target = modalTarget
    if (modalMode === 'delete') {
      closeModal()
      DriveCat.api('DELETE', '/cleaner/templates/' + encodeURIComponent(target)).then(function () {
        DriveCat.toast('模板已删除: ' + target, 'success')
        syncTemplates(state.templates.filter(function (t) { return t.name !== target }))
      }).catch(function () { DriveCat.toast('删除模板失败', 'error') })
      return
    }
    if (modalMode === 'update' || modalMode === 'overwrite') {
      closeModal()
      putTemplate(target, modalMode === 'update' ? '模板已更新: ' : '模板已保存: ')
      return
    }
    if (modalMode === 'confirm_execute') {
      closeModal()
      doExecute()
      return
    }
    if (modalMode === 'delete_task') {
      closeModal()
      DriveCat.api('DELETE', '/cleaner/tasks/' + encodeURIComponent(target)).then(function () {
        DriveCat.toast('定时任务已删除', 'success')
        loadTasks()
      }).catch(function (err) {
        DriveCat.toast('删除失败: ' + (err ? err.message : ''), 'error')
      })
      return
    }
    if (modalMode === 'clear_history') {
      closeModal()
      DriveCat.api('POST', '/cleaner/history/clear').then(function () {
        DriveCat.toast('清理历史已清空', 'success')
        state.historyOffset = 0
        loadHistory()
      }).catch(function () { DriveCat.toast('清空失败', 'error') })
      return
    }

    var name = document.getElementById('modal-input').value.trim()
    if (!name) {
      DriveCat.toast('请输入模板名称', 'warning')
      return
    }
    if (state.templates.some(function (t) { return t.name === name })) {
      openModal('overwrite', name)
      return
    }
    closeModal()
    putTemplate(name, '模板已保存: ')
  }

  // ══════════════════════════════════
  //  Tab 2: Scheduled Tasks
  // ══════════════════════════════════

  function loadTasks() {
    DriveCat.api('GET', '/cleaner/tasks').then(function (res) {
      state.tasks = res.tasks || []
      renderTasks()
      resizePanel()
    }).catch(function () {
      DriveCat.toast('定时任务加载失败', 'error')
    })
  }

  function renderTasks() {
    var container = document.getElementById('tasks-list')
    if (!state.tasks || state.tasks.length === 0) {
      container.innerHTML = '<div class="status-msg">暂无定时任务，可在向导第二步「存为定时任务」或点击右上角新建</div>'
      return
    }
    var html = ''
    state.tasks.forEach(function (t) {
      var targetPaths = (t.targets || []).map(function (x) { return x.path || x.name }).join('、')
      var schedText = t.schedule_type === 'daily'
        ? ('每日 ' + t.daily_time)
        : ('每 ' + t.interval_minutes + ' 分钟')
      var modeText = (t.rules && t.rules.mode === 'delete_matched') ? '黑名单清理' : '仅保留白名单'
      var lastRunText = t.last_run_at ? formatTimestamp(t.last_run_at) : '尚未执行'
      var summary = t.last_summary
        ? ('扫描 ' + t.last_summary.scanned_files + ' / 命中 ' + t.last_summary.matched_files +
           ' / 删除 ' + t.last_summary.deleted_files + ' 文件（' + formatSize(t.last_summary.freed_bytes || 0) + '）')
        : '—'
      var statusBadgeClass = t.last_status === 'success' ? 'ok' : (t.last_status === 'failed' ? 'danger' : 'warn')

      html += '<div class="task-card" data-tid="' + esc(t.id) + '">'
      html += '<div class="task-card-head">'
      html += '<span class="task-title">' + esc(t.name) + '</span>'
      html += '<div class="badges">'
      html += '<span class="badge ' + (t.enabled ? 'ok' : '') + '">' + (t.enabled ? '已启用' : '已停用') + '</span>'
      if (t.dry_run) html += '<span class="badge warn">Dry-Run 试跑</span>'
      if (t.running) html += '<span class="badge warn">运行中</span>'
      if (t.last_status) html += '<span class="badge ' + statusBadgeClass + '">上次: ' + esc(t.last_status) + '</span>'
      html += '</div></div>'
      html += '<div class="task-meta">'
      html += '<div>网盘：' + esc(t.drive_name || ('#' + t.drive_config_id)) + ' · 目录：' + esc(targetPaths) + '</div>'
      html += '<div>规则：' + esc(modeText) + ' · 周期：' + esc(schedText) + ' · 上次执行：' + esc(lastRunText) + '</div>'
      html += '<div>最近结果：' + esc(summary) + '</div>'
      html += '</div>'
      html += '<div class="task-actions">'
      html += '<button type="button" class="btn btn-sm btn-secondary" data-action="toggle" data-tid="' + esc(t.id) + '">' + (t.enabled ? '停用' : '启用') + '</button>'
      html += '<button type="button" class="btn btn-sm btn-secondary" data-action="dryrun" data-tid="' + esc(t.id) + '">立即试跑</button>'
      html += '<button type="button" class="btn btn-sm btn-primary" data-action="run" data-tid="' + esc(t.id) + '">立即执行</button>'
      html += '<button type="button" class="btn btn-sm btn-secondary" data-action="edit" data-tid="' + esc(t.id) + '">编辑</button>'
      html += '<button type="button" class="btn btn-sm btn-danger" data-action="delete" data-tid="' + esc(t.id) + '">删除</button>'
      html += '</div></div>'
    })
    container.innerHTML = html

    container.querySelectorAll('.task-actions button').forEach(function (btn) {
      btn.addEventListener('click', function () {
        var tid = btn.getAttribute('data-tid')
        var act = btn.getAttribute('data-action')
        if (act === 'toggle') toggleTask(tid)
        else if (act === 'dryrun') runTaskNow(tid, true)
        else if (act === 'run') runTaskNow(tid, false)
        else if (act === 'edit') openTaskModal(tid)
        else if (act === 'delete') openModal('delete_task', tid)
      })
    })
  }

  function toggleTask(tid) {
    DriveCat.api('POST', '/cleaner/tasks/' + encodeURIComponent(tid) + '/toggle', {})
      .then(function () {
        DriveCat.toast('任务状态已更新', 'success')
        loadTasks()
      }).catch(function () { DriveCat.toast('切换失败', 'error') })
  }

  function runTaskNow(tid, dryRun) {
    DriveCat.toast(dryRun ? '开始试跑扫描...' : '开始执行清理任务...', 'info')
    DriveCat.api('POST', '/cleaner/tasks/' + encodeURIComponent(tid) + '/run', { dry_run: dryRun })
      .then(function (res) {
        var h = res.history || {}
        DriveCat.toast(
          (dryRun ? '试跑完成：命中 ' + (h.matched_files || 0) + ' 个文件' : '执行完成：删除 ' + (h.deleted_files || 0) + ' 个文件'),
          h.status === 'failed' ? 'error' : 'success'
        )
        loadTasks()
      }).catch(function (err) {
        DriveCat.toast('执行失败: ' + (err ? err.message : ''), 'error')
      })
  }

  function openTaskModalFromWizard() {
    syncRulesFromForm()
    openTaskModal(null, true)
  }

  function openTaskModal(taskId, fromWizard) {
    var existing = taskId ? state.tasks.find(function (t) { return t.id === taskId }) : null
    state.editingTaskId = existing ? existing.id : null
    document.getElementById('task-modal-title').textContent = existing ? '编辑定时任务' : '新建定时清理任务'

    var defaultDriveId = existing ? existing.drive_config_id : (state.driveId || (state.drives[0] ? state.drives[0].id : 0))
    state.taskModalDriveId = defaultDriveId
    state.taskModalParentId = '0'
    state.taskModalBreadcrumb = [{ id: '0', name: '根目录' }]

    if (existing) {
      state.taskModalCheckedDirs = (existing.targets || []).slice()
      state.editingTaskRules = JSON.parse(JSON.stringify(existing.rules || defaultRules()))
      document.getElementById('task-name').value = existing.name || ''
      document.getElementById('task-preset-select').value = 'current'
      document.getElementById('task-schedule-type').value = existing.schedule_type || 'interval'
      document.getElementById('task-interval-minutes').value = String(existing.interval_minutes || 1440)
      document.getElementById('task-daily-time').value = existing.daily_time || '03:00'
      document.getElementById('task-concurrency').value = String(existing.concurrency || 3)
      document.getElementById('task-pause-ms').value = String(existing.pause_ms !== undefined ? existing.pause_ms : 500)
      document.getElementById('task-enabled').checked = !!existing.enabled
      document.getElementById('task-dry-run').checked = !!existing.dry_run
    } else {
      state.editingTaskRules = null
      var targets = fromWizard ? getActiveTargets() : (state.driveId ? getActiveTargets() : [])
      state.taskModalCheckedDirs = targets.slice()
      var targetHint = targets.length > 0 ? targets[0].name : '网盘'
      document.getElementById('task-name').value = '自动清理 · ' + targetHint
      document.getElementById('task-preset-select').value = fromWizard ? 'current' : 'video_only'
      document.getElementById('task-schedule-type').value = 'interval'
      document.getElementById('task-interval-minutes').value = '1440'
      document.getElementById('task-daily-time').value = '03:00'
      document.getElementById('task-concurrency').value = '3'
      document.getElementById('task-pause-ms').value = '500'
      document.getElementById('task-enabled').checked = true
      document.getElementById('task-dry-run').checked = true
    }

    onTaskScheduleTypeChange()
    renderTaskModalDriveSelect()
    updateTaskTargetSummary()
    if (state.taskModalDriveId) browseTaskModalDirs()
    document.getElementById('task-modal-overlay').style.display = 'flex'
  }

  function closeTaskModal() {
    document.getElementById('task-modal-overlay').style.display = 'none'
  }

  function onTaskScheduleTypeChange() {
    var t = document.getElementById('task-schedule-type').value
    document.getElementById('task-interval-group').style.display = t === 'interval' ? '' : 'none'
    document.getElementById('task-daily-group').style.display = t === 'daily' ? '' : 'none'
  }

  function renderTaskModalDriveSelect() {
    var sel = document.getElementById('task-drive-select')
    sel.innerHTML = '<option value="">— 请选择网盘 —</option>'
    state.drives.forEach(function (d) {
      var opt = document.createElement('option')
      opt.value = d.id
      opt.textContent = d.name + ' (' + d.drive_type + ')'
      if (d.id === state.taskModalDriveId) opt.selected = true
      sel.appendChild(opt)
    })
    sel.onchange = function () {
      state.taskModalDriveId = parseInt(this.value, 10) || 0
      state.taskModalParentId = '0'
      state.taskModalBreadcrumb = [{ id: '0', name: '根目录' }]
      state.taskModalCheckedDirs = []
      updateTaskTargetSummary()
      if (state.taskModalDriveId) browseTaskModalDirs()
    }
  }

  function browseTaskModalDirs() {
    if (!state.taskModalDriveId) return
    DriveCat.api('GET', '/cleaner/files?drive_config_id=' + state.taskModalDriveId + '&parent_id=' + encodeURIComponent(state.taskModalParentId))
      .then(function (data) {
        state.taskModalFiles = (data.files || []).filter(function (f) { return f.is_dir })
        renderTaskModalDirList()
        renderTaskModalBreadcrumb()
      }).catch(function () { /* ignore */ })
  }

  function renderTaskModalDirList() {
    var container = document.getElementById('task-dir-list')
    if (state.taskModalFiles.length === 0) {
      container.innerHTML = '<div class="status-msg" style="padding:14px">当前目录下无子目录</div>'
      return
    }
    var basePath = state.taskModalBreadcrumb.length <= 1
      ? '/'
      : '/' + state.taskModalBreadcrumb.slice(1).map(function (c) { return c.name }).join('/')
    var html = ''
    state.taskModalFiles.forEach(function (f) {
      var checked = state.taskModalCheckedDirs.some(function (d) { return d.id === f.id })
      var dirPath = basePath === '/' ? '/' + f.name : basePath + '/' + f.name
      html += '<div class="file-item' + (checked ? ' selected' : '') + '" data-id="' + esc(f.id) + '" data-name="' + esc(f.name) + '" data-path="' + esc(dirPath) + '">'
      html += '<input type="checkbox" class="file-check"' + (checked ? ' checked' : '') + '>'
      html += '<span class="file-icon">📁</span>'
      html += '<span class="file-name">' + esc(f.name) + '</span>'
      html += '</div>'
    })
    container.innerHTML = html
    container.querySelectorAll('.file-item').forEach(function (el) {
      el.addEventListener('click', function (e) {
        var id = el.getAttribute('data-id')
        var name = el.getAttribute('data-name')
        var path = el.getAttribute('data-path')
        if (e.target.tagName === 'INPUT') {
          var idx = state.taskModalCheckedDirs.findIndex(function (d) { return d.id === id })
          if (idx >= 0) state.taskModalCheckedDirs.splice(idx, 1)
          else state.taskModalCheckedDirs.push({ id: id, name: name, path: path })
          renderTaskModalDirList()
          updateTaskTargetSummary()
        } else {
          state.taskModalParentId = id
          state.taskModalBreadcrumb.push({ id: id, name: name })
          browseTaskModalDirs()
        }
      })
    })
  }

  function renderTaskModalBreadcrumb() {
    var container = document.getElementById('task-breadcrumb')
    var html = ''
    state.taskModalBreadcrumb.forEach(function (c, i) {
      if (i > 0) html += '<span class="sep">/</span>'
      html += '<span class="crumb" data-idx="' + i + '" data-id="' + esc(c.id) + '">' + esc(c.name) + '</span>'
    })
    container.innerHTML = html
    container.querySelectorAll('.crumb').forEach(function (el) {
      el.addEventListener('click', function () {
        var idx = parseInt(el.getAttribute('data-idx'), 10)
        state.taskModalParentId = el.getAttribute('data-id')
        state.taskModalBreadcrumb = state.taskModalBreadcrumb.slice(0, idx + 1)
        browseTaskModalDirs()
      })
    })
  }

  function updateTaskTargetSummary() {
    var el = document.getElementById('task-target-summary')
    if (state.taskModalCheckedDirs.length > 0) {
      el.textContent = '已选目录：' + state.taskModalCheckedDirs.map(function (d) { return d.path }).join('、')
    } else {
      el.textContent = '请在下方勾选至少 1 个目标目录'
    }
  }

  function saveTaskFromModal() {
    var name = document.getElementById('task-name').value.trim()
    if (!name) { DriveCat.toast('请输入任务名称', 'warning'); return }
    if (!state.taskModalDriveId) { DriveCat.toast('请选择网盘', 'warning'); return }
    if (state.taskModalCheckedDirs.length === 0) { DriveCat.toast('请勾选至少 1 个目标目录', 'warning'); return }

    var presetChoice = document.getElementById('task-preset-select').value
    var rules = state.editingTaskRules || state.rules
    if (presetChoice !== 'current') {
      var found = state.presets.find(function (p) { return p.id === presetChoice })
      if (found) rules = found.rules
    }

    var matchedDrive = state.drives.find(function (d) { return d.id === state.taskModalDriveId })
    var schedType = document.getElementById('task-schedule-type').value
    var dailyTime = document.getElementById('task-daily-time').value.trim() || '03:00'

    var payload = {
      id: state.editingTaskId,
      name: name,
      enabled: document.getElementById('task-enabled').checked,
      drive_config_id: state.taskModalDriveId,
      drive_name: matchedDrive ? matchedDrive.name : '',
      targets: state.taskModalCheckedDirs,
      rules: rules,
      schedule_type: schedType,
      interval_minutes: Math.max(10, parseInt(document.getElementById('task-interval-minutes').value, 10) || 1440),
      daily_time: dailyTime,
      dry_run: document.getElementById('task-dry-run').checked,
      concurrency: Math.max(1, parseInt(document.getElementById('task-concurrency').value, 10) || 3),
      pause_ms: Math.max(0, parseInt(document.getElementById('task-pause-ms').value, 10) || 500),
    }

    DriveCat.api('POST', '/cleaner/tasks', payload).then(function () {
      closeTaskModal()
      DriveCat.toast('定时任务已保存', 'success')
      switchTab('tasks')
    }).catch(function (err) {
      DriveCat.toast('保存失败: ' + (err ? err.message : ''), 'error')
    })
  }

  // ══════════════════════════════════
  //  Tab 3: History
  // ══════════════════════════════════

  function loadHistory() {
    DriveCat.api('GET', '/cleaner/history?limit=' + state.historyLimit + '&offset=' + state.historyOffset)
      .then(function (res) {
        state.historyItems = res.items || []
        state.historyTotal = res.total || 0
        renderHistory()
        resizePanel()
      }).catch(function () {
        DriveCat.toast('历史记录加载失败', 'error')
      })
  }

  function renderHistory() {
    var container = document.getElementById('history-list')
    var pag = document.getElementById('history-pagination')
    document.getElementById('history-summary').textContent = '共 ' + state.historyTotal + ' 条清理记录（上限保留最近 200 条）'

    if (!state.historyItems || state.historyItems.length === 0) {
      container.innerHTML = '<div class="status-msg">暂无清理历史记录</div>'
      pag.style.display = 'none'
      return
    }

    var html = ''
    state.historyItems.forEach(function (h) {
      var targetPaths = (h.targets || []).map(function (t) { return t.path || t.name }).join('、')
      var statusCls = h.status === 'success' ? 'ok' : (h.status === 'failed' ? 'danger' : 'warn')
      var triggerMap = { manual: '手动清理', scheduled: '定时巡检', manual_task: '手动触发任务' }
      var triggerText = triggerMap[h.trigger] || h.trigger

      html += '<div class="history-card">'
      html += '<div class="history-card-head">'
      html += '<span class="history-title">' + esc(h.task_name || '清理记录') + '</span>'
      html += '<div class="badges">'
      html += '<span class="badge">' + esc(triggerText) + '</span>'
      if (h.dry_run) html += '<span class="badge warn">试跑</span>'
      html += '<span class="badge ' + statusCls + '">' + esc(h.status) + '</span>'
      html += '</div></div>'
      html += '<div class="history-meta">'
      html += '<div>时间：' + esc(formatTimestamp(h.ran_at)) + ' · 网盘：' + esc(h.drive_name || ('#' + h.drive_config_id)) + ' · 目录：' + esc(targetPaths) + '</div>'
      html += '<div>扫描 ' + (h.scanned_files || 0) + ' · 命中 ' + (h.matched_files || 0) + ' · 删除文件 ' + (h.deleted_files || 0) + ' · 删除目录 ' + (h.deleted_dirs || 0) + ' · 释放 ' + formatSize(h.freed_bytes || 0) + ' · 失败 ' + (h.failed || 0) + '</div>'
      html += '</div>'

      var samples = h.sample_items || []
      var errs = h.errors || []
      if (samples.length > 0 || errs.length > 0) {
        html += '<details class="history-details"><summary>查看明细样本 (' + samples.length + ')</summary><div class="history-samples">'
        errs.forEach(function (er) {
          html += '<div class="history-sample-row"><span>[错误] ' + esc(er.path || '') + '</span><span style="color:var(--dc-error)">' + esc(er.error || '') + '</span></div>'
        })
        samples.forEach(function (it) {
          html += '<div class="history-sample-row"><span>' + esc(it.path || it.name) + '</span><span>' + esc(formatSize(it.size || 0)) + ' · ' + esc(it.status || '') + '</span></div>'
        })
        html += '</div></details>'
      }
      html += '</div>'
    })
    container.innerHTML = html

    if (state.historyTotal > state.historyLimit) {
      pag.style.display = 'flex'
      var curPage = Math.floor(state.historyOffset / state.historyLimit) + 1
      var totalPages = Math.ceil(state.historyTotal / state.historyLimit)
      document.getElementById('history-page-info').textContent = curPage + ' / ' + totalPages
      document.getElementById('btn-hist-prev').disabled = state.historyOffset <= 0
      document.getElementById('btn-hist-next').disabled = state.historyOffset + state.historyLimit >= state.historyTotal
    } else {
      pag.style.display = 'none'
    }
  }

  function prevHistoryPage() {
    state.historyOffset = Math.max(0, state.historyOffset - state.historyLimit)
    loadHistory()
  }

  function nextHistoryPage() {
    if (state.historyOffset + state.historyLimit < state.historyTotal) {
      state.historyOffset += state.historyLimit
      loadHistory()
    }
  }

  function confirmClearHistory() {
    openModal('clear_history')
  }

  // ══════════════════════════════════
  //  Helpers
  // ══════════════════════════════════

  function resizePanel() {
    var max = state.mode === 'contextmenu' ? (window.innerWidth <= 600 ? 520 : 620) : 780
    DriveCat.resize(max)
  }

  function formatSize(bytes) {
    if (!bytes || bytes <= 0) return '0 B'
    var units = ['B', 'KB', 'MB', 'GB', 'TB']
    var i = 0
    var b = bytes
    while (b >= 1024 && i < units.length - 1) { b /= 1024; i++ }
    return (i > 0 ? b.toFixed(1) : String(b)) + ' ' + units[i]
  }

  function formatElapsed(ms) {
    var s = ms / 1000
    if (s < 60) return s.toFixed(1) + ' 秒'
    return Math.floor(s / 60) + ' 分 ' + Math.round(s % 60) + ' 秒'
  }

  function formatTimestamp(ts) {
    if (!ts) return '—'
    var d = new Date(ts * 1000)
    var pad = function (n) { return n < 10 ? '0' + n : String(n) }
    return d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate()) +
      ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes()) + ':' + pad(d.getSeconds())
  }

  function esc(s) {
    if (s === null || s === undefined) return ''
    var d = document.createElement('div')
    d.textContent = String(s)
    return d.innerHTML
  }

  window.App = {
    switchTab: switchTab,
    onStepBarClick: onStepBarClick,
    goStep: goStep,
    clearSelection: clearSelection,
    setRuleMode: setRuleMode,
    applyKeepVideoOnly: applyKeepVideoOnly,
    appendKeepSubtitles: appendKeepSubtitles,
    fillExemptSubtitles: fillExemptSubtitles,
    appendDeleteImages: appendDeleteImages,
    appendDeleteJunk: appendDeleteJunk,
    clearInput: clearInput,
    setSizePreset: setSizePreset,
    loadTemplate: loadTemplate,
    updateTemplate: updateTemplate,
    saveTemplate: saveTemplate,
    deleteTemplate: deleteTemplate,
    closeModal: closeModal,
    confirmModal: confirmModal,
    startScan: startScan,
    setPreviewView: setPreviewView,
    renderPreviewList: renderPreviewList,
    toggleSelectAllMatched: toggleSelectAllMatched,
    confirmExecute: confirmExecute,
    loadTasks: loadTasks,
    openTaskModal: openTaskModal,
    openTaskModalFromWizard: openTaskModalFromWizard,
    closeTaskModal: closeTaskModal,
    onTaskScheduleTypeChange: onTaskScheduleTypeChange,
    saveTaskFromModal: saveTaskFromModal,
    loadHistory: loadHistory,
    prevHistoryPage: prevHistoryPage,
    nextHistoryPage: nextHistoryPage,
    confirmClearHistory: confirmClearHistory,
  }

  document.addEventListener('keydown', function (e) {
    if (e.isComposing || e.keyCode === 229) return
    if (e.key === 'Escape') {
      if (document.getElementById('modal-overlay').style.display === 'flex') closeModal()
      else if (document.getElementById('task-modal-overlay').style.display === 'flex') closeTaskModal()
    } else if (
      e.key === 'Enter' &&
      document.getElementById('modal-overlay').style.display === 'flex' &&
      modalMode === 'save' &&
      !e.repeat &&
      e.target === document.getElementById('modal-input')
    ) {
      e.preventDefault()
      confirmModal()
    }
  })

  if (window.DriveCatDropdown) {
    document.querySelectorAll('select').forEach(function (s) {
      window.DriveCatDropdown.enhance(s)
    })
  }
})()
