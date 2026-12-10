/**
 * DriveCat Plugin SDK v1
 *
 * 用法：在插件 UI 的 HTML 中引入此脚本，然后调用 DriveCat.onInit(callback)。
 *
 *   <script src="../_shared/sdk.js"></script>
 *   <script>
 *     DriveCat.onInit((ctx) => {
 *       // ctx.drive_id, ctx.parent_id, ctx.selected_file, ctx.plugin_id ...
 *     })
 *   </script>
 *
 * SDK 会自动处理：
 *   - host.init 握手（token + cssVars 注入）
 *   - 插件令牌续期：令牌 30 分钟有效，宿主到期前会推送新令牌（host.token）；
 *     请求遇到 401 时 SDK 也会向宿主要一个新令牌再重试一次
 *   - DriveCat.api(method, path, body) — 带鉴权的插件 API 调用（自动续期）
 *   - DriveCat.fetch(path, init) — 同上，但返回原始 Response（流式响应、自己解析错误信息时用）
 *   - DriveCat.getToken() / DriveCat.refreshToken() — 自己拼请求时取令牌 / 401 后换新令牌
 *   - DriveCat.toast(message, type) — 宿主 toast 通知
 *   - DriveCat.resize() — 通知宿主调整 iframe 高度
 *   - DriveCat.close() — 通知宿主关闭插件
 *
 * 不要把令牌缓存在自己的变量里：它会被续期替换，每次请求时调用 DriveCat.getToken()。
 */
;(function () {
  'use strict'

  let _token = ''
  let _context = {}
  let _initCallback = null
  const API_BASE = window.location.origin
  const PROTOCOL = 'drivecat.plugin.v1'
  // 向宿主要新令牌最多等这么久（旧版宿主不认识 plugin.token.request，不会回复）
  const TOKEN_REQUEST_TIMEOUT_MS = 10000
  let _tokenRequest = null  // { promise, resolve, reject, timer }

  function _settleTokenRequest(token, error) {
    var req = _tokenRequest
    if (!req) return
    _tokenRequest = null
    clearTimeout(req.timer)
    if (token) req.resolve(token)
    else req.reject(error || new Error('无法获取新的插件令牌'))
  }

  // ── 监听宿主消息 ──
  window.addEventListener('message', function (e) {
    if (!e.data || e.data.protocol !== PROTOCOL) return
    // 只认宿主（父窗口）发来的消息；同文档里自己 dispatch 的事件 source 为 null，照常处理
    if (e.source && e.source !== window.parent) return
    if (e.data.type === 'host.token') {
      var p = e.data.payload || {}
      if (p.token) {
        _token = p.token
        _settleTokenRequest(p.token)
      } else {
        _settleTokenRequest(null, new Error('登录已过期，请刷新页面'))
      }
      return
    }
    if (e.data.type === 'host.init') {
      _token = e.data.payload.token
      _context = e.data.payload.context || {}

      // 注入宿主 CSS 变量
      var root = document.documentElement
      var cssVars = e.data.payload.cssVars
      if (cssVars) {
        for (var key in cssVars) {
          if (cssVars.hasOwnProperty(key)) {
            root.style.setProperty(key, cssVars[key])
          }
        }
      }

      // 记录亮/暗主题，插件可按需差异化样式（如浅色下输入框用白底）
      if (e.data.payload.theme) {
        root.setAttribute('data-theme', e.data.payload.theme)
      }

      if (typeof _initCallback === 'function') {
        _initCallback(_context)
      }
    }
  })

  // ── 公开 API ──
  window.DriveCat = {
    /**
     * 注册初始化回调。host.init 完成后会调用 callback(context)。
     */
    onInit: function (callback) {
      _initCallback = callback
    },

    /**
     * 获取当前上下文。
     */
    getContext: function () {
      return _context
    },

    /**
     * 当前插件令牌。会被续期替换，每次发请求时再取，不要缓存。
     * @returns {string}
     */
    getToken: function () {
      return _token
    },

    /**
     * 向宿主要一个新的插件令牌（请求返回 401 后调用）。并发调用共用同一次请求。
     * 宿主主登录也失效、或宿主版本太旧不支持续期时 reject。
     * @returns {Promise<string>}
     */
    refreshToken: function () {
      if (_tokenRequest) return _tokenRequest.promise
      var req = {}
      req.promise = new Promise(function (resolve, reject) {
        req.resolve = resolve
        req.reject = reject
      })
      req.timer = setTimeout(function () {
        if (_tokenRequest === req) _settleTokenRequest(null, new Error('登录已过期，请刷新页面'))
      }, TOKEN_REQUEST_TIMEOUT_MS)
      _tokenRequest = req
      window.parent.postMessage({ protocol: PROTOCOL, type: 'plugin.token.request' }, '*')
      return req.promise
    },

    /**
     * 带鉴权的 fetch，返回原始 Response。路径自动添加 /api/plugins/{plugin_id} 前缀。
     * 遇到 401 会换新令牌重试一次；换不到就把 401 原样返回。
     * @param {string} path - 相对路径，如 /rename/execute
     * @param {RequestInit} [init] - 同 fetch；headers 可以是普通对象
     * @returns {Promise<Response>}
     */
    fetch: function (path, init) {
      var pluginId = _context.plugin_id || ''
      var url = API_BASE + '/api/plugins/' + pluginId + path
      init = init || {}
      function send() {
        var headers = new Headers(init.headers || {})
        headers.set('Authorization', 'Bearer ' + _token)
        var opts = {}
        for (var k in init) {
          if (Object.prototype.hasOwnProperty.call(init, k)) opts[k] = init[k]
        }
        opts.headers = headers
        return fetch(url, opts)
      }
      return send().then(function (r) {
        if (r.status !== 401) return r
        return window.DriveCat.refreshToken().then(
          function () {
            if (r.body && r.body.cancel) r.body.cancel().catch(function () {})
            return send()
          },
          function () { return r }
        )
      })
    },

    /**
     * 发起插件 API 请求。路径自动添加 /api/plugins/{plugin_id} 前缀。
     * @param {string} method - HTTP 方法
     * @param {string} path - 相对路径，如 /rename/preview
     * @param {object} [body] - 请求体
     * @returns {Promise<any>}
     */
    api: function (method, path, body) {
      return window.DriveCat.fetch(path, {
        method: method,
        headers: { 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined,
      }).then(function (r) {
        if (!r.ok) throw new Error('API ' + r.status)
        return r.json()
      })
    },

    /**
     * 在宿主显示 toast 通知。
     * @param {string} message
     * @param {'info'|'success'|'error'|'warning'} [type='info']
     */
    toast: function (message, type) {
      window.parent.postMessage(
        {
          protocol: 'drivecat.plugin.v1',
          type: 'plugin.toast',
          payload: { message: message, type: type || 'info' },
        },
        '*'
      )
    },

    /**
     * 通知宿主调整 iframe 高度。
     * @param {number} [maxHeight=700] - 最大高度
     */
    resize: function (maxHeight) {
      // 测量 body 而非 documentElement——iframe 中 documentElement.scrollHeight
      // 永远 >= 视口高度，导致 iframe 只涨不缩。
      // data-resizing 标记让插件 CSS 借机展开内部滚动容器（overflow:auto 的
      // 子元素不会把溢出内容计入祖先 scrollHeight，不展开会测出偏小的高度）
      var body = document.body
      var prevH = body.style.height
      var prevO = body.style.overflow
      body.setAttribute('data-resizing', '')
      body.style.height = '0'
      body.style.overflow = 'visible'
      var h = body.scrollHeight
      body.removeAttribute('data-resizing')
      body.style.height = prevH
      body.style.overflow = prevO
      var max = maxHeight || 700
      window.parent.postMessage(
        {
          protocol: 'drivecat.plugin.v1',
          type: 'plugin.resize',
          payload: { height: Math.min(h, max) },
        },
        '*'
      )
    },

    /**
     * 通知宿主关闭插件面板。
     */
    close: function () {
      window.parent.postMessage(
        {
          protocol: 'drivecat.plugin.v1',
          type: 'plugin.close',
        },
        '*'
      )
    },
  }
})()
