(function () {
  "use strict";

  function mount(root, context) {
  context = context || {};
  if (
    typeof globalThis.__HyperGlassDeviceManagerMount === "function" &&
    typeof HTMLElement !== "undefined" &&
    (root instanceof HTMLElement ||
      (root &&
        typeof root.querySelector === "function" &&
        root.querySelector(".dm-shell") instanceof HTMLElement))
  ) {
    return globalThis.__HyperGlassDeviceManagerMount(root, context);
  }
  var active = true;

  var LIVE_POLL_MS = 2000;
  var DETAILS_POLL_MS = 15000;
  var LIVE_TIMEOUT_MS = context.liveTimeoutMs || 8000;
  var DETAILS_TIMEOUT_MS = context.detailsTimeoutMs || 20000;
  var POLICY_TIMEOUT_MS = context.policyTimeoutMs || 8000;
  var HISTORY_MAX_GAP_MS = 180000;
  var liveTimer = null;
  var detailsTimer = null;
  var liveIssuedSeq = 0;
  var liveAcceptedSeq = 0;
  var liveInFlightSeq = null;
  var liveInvalidatedSeq = 0;
  var liveInFlightControls = [];
  var detailsIssuedSeq = 0;
  var detailsAcceptedSeq = 0;
  var detailsInFlightSeq = null;
  var detailsInFlightControls = [];
  var upsMutating = false;
  var upsMutationSeq = 0;
  var upsSyncState = "idle";
  var lastRenderedUpsPolicy = false;
  var upsPostControl = null;
  var clientId =
    (context && context.clientId) ||
    "dm-ui-" +
      (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
        ? crypto.randomUUID()
        : Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10));

  function scheduleTimeout(fn, ms) {
    if (window && typeof window.setTimeout === "function") {
      return window.setTimeout(fn, ms);
    }
    if (typeof setTimeout === "function") {
      var timer = setTimeout(fn, ms);
      if (timer && typeof timer.unref === "function") {
        timer.unref();
      }
      return timer;
    }
    return null;
  }

  function cancelTimeout(id) {
    if (id == null) return;
    if (window && typeof window.clearTimeout === "function") {
      window.clearTimeout(id);
    } else if (typeof clearTimeout === "function") {
      clearTimeout(id);
    }
  }
  var currentHistoryMetric = "cpuPercent";
  var latestHistoryPoints = [];

  function $(id) {
    return root.querySelector('#' + id);
  }

  function sanitizeMetaValue(val) {
    var trimmed = String(val == null ? "" : val).trim();
    if (!trimmed || /^__[A-Z0-9_]+__$/.test(trimmed)) return "";
    return trimmed;
  }

  function metaContent(name) {
    if (name === 'session-token' && context.session) return sanitizeMetaValue(context.session);
    if (name === 'csrf-token' && context.csrf) return sanitizeMetaValue(context.csrf);
    if (name === 'plugin-base-path' && context.basePath) return sanitizeMetaValue(context.basePath);
    var el = root.querySelector('meta[name="' + name + '"]');
    return el ? sanitizeMetaValue(el.getAttribute("content") || "") : "";
  }

  function stripWinDrivePrefix(p) {
    return String(p || "").replace(/^\/[A-Za-z]:(?=\/|$)/, "");
  }

  function resolveApiUrl(subPath) {
    var injected = stripWinDrivePrefix(metaContent('plugin-base-path')).replace(/\/+$/, "");
    if (injected.indexOf('/plugin/') === 0 || injected === '/apps/devicemanager') return injected + '/api/' + subPath.replace(/^\/+/, '');
    var pathname = stripWinDrivePrefix(window.location.pathname || "/");
    var appSubMatch = pathname.match(/^(\/plugin\/[^\/]+\/pluginhub\/apps\/[^\/]+)/);
    var match = appSubMatch || pathname.match(/(\/plugin\/[^\/]+\/[^\/]+)/);
    var prefix = match
      ? match[1]
      : pathname.replace(/\/index\.html$/, "").replace(/\/$/, "");
    return prefix + "/api/" + subPath.replace(/^\/+/, "");
  }

  var returnLink = $('returnToMarket');
  var onReturnClick = null;
  if (returnLink) {
    if (typeof context.onReturn === 'function') {
      returnLink.hidden = false;
      onReturnClick = function (event) {
        event.preventDefault();
        context.onReturn();
      };
      returnLink.addEventListener('click', onReturnClick);
    } else {
      returnLink.hidden = true;
    }
  }

  function authHeaders(withCsrf) {
    var headers = { Accept: "application/json" };
    var sess = metaContent("session-token");
    if (sess && sess.indexOf("__") !== 0) {
      headers["X-DeviceManager-Session"] = sess;
    }
    if (withCsrf) {
      var csrf = metaContent("csrf-token");
      if (csrf && csrf.indexOf("__") !== 0) {
        headers["X-CSRF-Token"] = csrf;
      }
    }
    return headers;
  }

  function esc(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function finiteNumberOrNull(val) {
    if (typeof val === "number") return isFinite(val) ? val : null;
    if (typeof val === "string" && val.trim() !== "") {
      var parsed = Number(val);
      return isFinite(parsed) ? parsed : null;
    }
    return null;
  }

  function fmtBytes(bytes) {
    var n = finiteNumberOrNull(bytes);
    if (n == null || n < 0) return "未知";
    var units = ["B", "KB", "MB", "GB", "TB"];
    var i = 0;
    while (n >= 1024 && i < units.length - 1) {
      n /= 1024;
      i++;
    }
    return (n >= 10 || i === 0 ? n.toFixed(0) : n.toFixed(1)) + " " + units[i];
  }

  function fmtRate(bps) {
    var n = finiteNumberOrNull(bps);
    if (n == null || n < 0) return "未知";
    return fmtBytes(n) + "/s";
  }

  function fmtUptime(sec) {
    var n = finiteNumberOrNull(sec);
    if (n == null || n < 0) return "未知";
    var s = Math.floor(n);
    var d = Math.floor(s / 86400);
    var h = Math.floor((s % 86400) / 3600);
    var m = Math.floor((s % 3600) / 60);
    if (d > 0) return d + " 天 " + h + " 小时";
    if (h > 0) return h + " 小时 " + m + " 分";
    return m + " 分钟";
  }

  function fmtDuration(sec) {
    var n = finiteNumberOrNull(sec);
    if (n == null || n < 0) return "—";
    var s = Math.max(0, Math.floor(n));
    var m = Math.floor(s / 60);
    var rem = s % 60;
    return m + " 分 " + rem + " 秒";
  }

  function setBar(id, pct) {
    var el = $(id);
    if (!el) return;
    var n = finiteNumberOrNull(pct);
    if (n == null) {
      el.style.width = "0%";
      return;
    }
    el.style.width = Math.min(100, Math.max(0, n)) + "%";
  }

  function showError(msg) {
    var banner = $("errorBanner");
    if (!banner) return;
    if (!msg) {
      banner.hidden = true;
      banner.textContent = "";
    } else {
      banner.hidden = false;
      banner.textContent = msg;
    }
  }

  function renderLive(data) {
    $("hostMeta").textContent =
      (data.hostname || "NAS") +
      " · 内核 " +
      (data.kernel || "—") +
      " · 运行 " +
      fmtUptime(data.uptimeSec);
    $("updatedAt").textContent = "更新于 " + (data.updatedAt || "—");

    var cpu = data.cpu || {};
    $("cpuPercent").textContent = cpu.percent != null ? cpu.percent.toFixed(1) + "%" : "未知";
    $("cpuSource").textContent =
      cpu.source === "proc_stat"
        ? "计数器差分"
        : cpu.source === "load_average_fallback"
        ? "负载估算回退"
        : "不可用";
    setBar("cpuBar", cpu.percent);
    var load = cpu.load || {};
    var l1 = load.load1 != null ? load.load1 : "—";
    var l5 = load.load5 != null ? load.load5 : "—";
    var l15 = load.load15 != null ? load.load15 : "—";
    $("cpuLoad").textContent =
      "核心 " + (cpu.cores || "—") + " · 负载 " + l1 + " / " + l5 + " / " + l15;

    var mem = data.memory || {};
    $("memPercent").textContent = mem.percent != null ? mem.percent.toFixed(1) + "%" : "未知";
    $("memSource").textContent = mem.source === "proc_meminfo" ? "proc_meminfo" : "不可用";
    setBar("memBar", mem.percent);
    $("memDetail").textContent =
      "已用 " + fmtBytes(mem.usedBytes) + " / 总计 " + fmtBytes(mem.totalBytes);

    var st = data.storage || {};
    $("storageMount").textContent = st.mount || "/nas/pool0";
    $("storagePercent").textContent = st.percent != null ? st.percent.toFixed(1) + "%" : "未知";
    setBar("storageBar", st.percent);
    $("storageDetail").textContent =
      "已用 " + fmtBytes(st.usedBytes) + " / 总计 " + fmtBytes(st.totalBytes);

    var net = data.network || {};
    var ifaces = net.interfaces && net.interfaces.length ? net.interfaces.join(", ") : "无活动网卡";
    $("netIfaces").textContent = ifaces;
    $("netRx").textContent = fmtRate(net.rxBps);
    $("netTx").textContent = fmtRate(net.txBps);

    var dio = data.diskIo || {};
    var devs = dio.devices && dio.devices.length ? dio.devices.join(", ") : "无物理盘";
    $("diskDevices").textContent = devs;
    $("diskRead").textContent = fmtRate(dio.readBps);
    $("diskWrite").textContent = fmtRate(dio.writeBps);

    renderSensors(data.sensors || {});
    renderUps(data.ups || {});
  }

  function renderSensors(sensors) {
    var summary = sensors.summary || {};
    if (summary.maxCelsius != null) {
      $("peakTempVal").textContent = summary.maxCelsius.toFixed(1) + " °C";
      $("peakTempSource").textContent = (summary.sensorSource || "sensor") + " · " + (summary.chip || "");
      $("peakTempLabel").textContent = "最高温度传感器：" + (summary.sensorLabel || summary.chip || "未知");
    } else {
      $("peakTempVal").textContent = "未知";
      $("peakTempSource").textContent = "未检测到";
      $("peakTempLabel").textContent = "未读取到有效温度传感器";
    }

    var temps = sensors.temperatures || [];
    var fans = sensors.fans || [];
    $("sensorCount").textContent = "温度 " + temps.length + " · 风扇 " + fans.length;

    var tempBox = $("tempList");
    if (!temps.length) {
      tempBox.innerHTML = '<p class="dm-empty">未检测到温度传感器</p>';
    } else {
      tempBox.innerHTML = temps
        .map(function (t) {
          var cNum = finiteNumberOrNull(t.celsius);
          var hot = cNum != null && cNum >= 70;
          return (
            '<div class="dm-chip' +
            (hot ? " hot" : "") +
            '">' +
            '<div class="dm-chip-name">' +
            esc(t.label) +
            " (" +
            esc(t.source) +
            "/" +
            esc(t.chip) +
            ")</div>" +
            '<div class="dm-chip-val">' +
            (cNum != null ? cNum.toFixed(1) : "—") +
            " °C</div>" +
            "</div>"
          );
        })
        .join("");
    }

    var fanBox = $("fanList");
    if (!fans.length) {
      fanBox.innerHTML = '<p class="dm-empty">未检测到风扇转速传感器</p>';
    } else {
      fanBox.innerHTML = fans
        .map(function (f) {
          return (
            '<div class="dm-chip">' +
            '<div class="dm-chip-name">' +
            esc(f.label) +
            " (" +
            esc(f.chip) +
            ")</div>" +
            '<div class="dm-chip-val">' +
            esc(f.rpm) +
            " RPM</div>" +
            "</div>"
          );
        })
        .join("");
    }
  }

  function renderUps(ups) {
    lastRenderedUpsPolicy = Boolean(ups.policyEnabled);
    var toggle = $("upsPolicyToggle");
    if (toggle) {
      toggle.checked = Boolean(ups.policyEnabled);
      toggle.disabled = Boolean(upsMutating);
    }
    if (upsSyncState === "reconciling") {
      $("upsPolicyState").textContent = "策略提交结果待确认，正在向服务端对账…";
    } else if (upsSyncState === "unconfirmed") {
      $("upsPolicyState").textContent = "策略状态未确认（对账失败，请点击立即刷新重新同步）";
    } else {
      $("upsPolicyState").textContent = ups.policyEnabled
        ? "已启用（连续 UPS 供电 300 秒关机）"
        : "已关闭（仅监控状态，不自动关机）";
    }

    var badge = $("upsBadge");
    if (!ups.available) {
      badge.className = "dm-pill";
      badge.textContent = "固件 UPS 不可用";
      $("upsState").textContent = "无法读取";
      $("upsHealth").textContent = "未知";
      $("upsCountdown").textContent = "未检测到 UCI 供电状态";
      return;
    }

    $("upsState").textContent =
      ups.state === "ADAPTER"
        ? "适配器供电 (ADAPTER)"
        : ups.state === "UPS"
        ? "UPS 后备供电 (UPS)"
        : "未确认";
    $("upsHealth").textContent =
      ups.health === "HEALTH"
        ? "正常 (HEALTH)"
        : ups.health === "UNHEALTH"
        ? "异常 (UNHEALTH)"
        : "未确认";

    if (ups.health === "UNHEALTH") {
      badge.className = "dm-pill alert";
      badge.textContent = "电源异常";
    } else if (ups.state === "UPS") {
      badge.className = "dm-pill warn";
      badge.textContent = "后备供电中";
    } else if (ups.state === "ADAPTER" && ups.health === "HEALTH") {
      badge.className = "dm-pill ok";
      badge.textContent = "供电正常";
    } else {
      badge.className = "dm-pill warn";
      badge.textContent = "状态未确认";
    }

    var timer = ups.timer || {};
    if (!ups.policyEnabled) {
      $("upsCountdown").textContent = "自动关机未启用";
    } else if (ups.state === "UPS" && timer.active) {
      var rem =
        timer.remainingSec != null && !isNaN(timer.remainingSec)
          ? Number(timer.remainingSec)
          : Math.max(0, (Number(ups.shutdownAfterSec) || 300) - Number(timer.elapsedSec || 0));
      $("upsCountdown").textContent =
        "已持续 " +
        fmtDuration(timer.elapsedSec) +
        " · 剩余 " +
        fmtDuration(rem) +
        " 后关机";
    } else if (ups.state === "UPS" && !timer.active) {
      $("upsCountdown").textContent = "已开启保护（等待后端确认启动计时）";
    } else {
      $("upsCountdown").textContent = "待机（连续后备供电 5 分钟触发）";
    }
  }

  function renderHistoryChart() {
    var box = $("historyBox");
    var rawPoints = latestHistoryPoints || [];
    var valid = [];
    var allTimestamps = [];
    var sawMissingSinceLastValid = false;

    for (var i = 0; i < rawPoints.length; i++) {
      var pt = rawPoints[i];
      if (!pt) continue;
      var atNum = Number(pt.at);
      var hasValidAt = isFinite(atNum) && atNum > 0;
      if (hasValidAt) {
        allTimestamps.push(atNum);
      }
      var rawVal = pt[currentHistoryMetric];
      var numVal = finiteNumberOrNull(rawVal);
      var hasValue = numVal != null;
      if (!hasValue) {
        if (valid.length > 0) {
          sawMissingSinceLastValid = true;
        }
        continue;
      }
      var prev = valid.length > 0 ? valid[valid.length - 1] : null;
      var timeGapExceeded =
        prev !== null &&
        hasValidAt &&
        isFinite(prev.at) &&
        prev.at > 0 &&
        (atNum - prev.at > HISTORY_MAX_GAP_MS || atNum < prev.at);
      valid.push({
        at: atNum,
        value: numVal,
        hasGapBefore: prev !== null && (sawMissingSinceLastValid || timeGapExceeded),
      });
      sawMissingSinceLastValid = false;
    }

    if (!valid.length) {
      box.innerHTML = '<p class="dm-empty">暂无历史采样点（后台每 60 秒自动记录一次）</p>';
      return;
    }
    var values = valid.map(function (item) {
      return item.value;
    });
    var minVal = Math.min.apply(null, values);
    var maxVal = Math.max.apply(null, values);
    var span = maxVal - minVal || 1;
    var w = 720;
    var h = 120;
    var domainStartAt =
      allTimestamps.length > 0 ? Math.min.apply(null, allTimestamps) : valid[0].at;
    var domainEndAt =
      allTimestamps.length > 0
        ? Math.max.apply(null, allTimestamps)
        : valid[valid.length - 1].at;
    var timeSpan = domainEndAt - domainStartAt;
    var useTimeAxis = isFinite(timeSpan) && timeSpan > 0;

    var plotted = valid.map(function (item, idx) {
      var ratioX =
        valid.length === 1 && !useTimeAxis
          ? 0.5
          : useTimeAxis && isFinite(item.at) && item.at > 0
          ? Math.max(0, Math.min(1, (item.at - domainStartAt) / timeSpan))
          : valid.length === 1
          ? 0.5
          : idx / (valid.length - 1);
      var x = (valid.length === 1 && !useTimeAxis ? w / 2 : ratioX * (w - 20) + 10).toFixed(1);
      var y = (h - 14 - ((item.value - minVal) / span) * (h - 28)).toFixed(1);
      return { x: x, y: y, hasGapBefore: item.hasGapBefore };
    });

    var segments = [];
    for (var j = 0; j < plotted.length; j++) {
      if (j === 0 || plotted[j].hasGapBefore) {
        segments.push([plotted[j]]);
      } else {
        segments[segments.length - 1].push(plotted[j]);
      }
    }

    var linePath = segments
      .map(function (seg) {
        if (seg.length === 1) {
          return "M " + seg[0].x + " " + seg[0].y + " L " + seg[0].x + " " + seg[0].y;
        }
        return (
          "M " +
          seg[0].x +
          " " +
          seg[0].y +
          " " +
          seg
            .slice(1)
            .map(function (p) {
              return "L " + p.x + " " + p.y;
            })
            .join(" ")
        );
      })
      .join(" ");

    var latestVal = values[values.length - 1];
    var unitLabel =
      currentHistoryMetric.indexOf("Bps") >= 0
        ? fmtRate(latestVal)
        : currentHistoryMetric === "maxTempCelsius"
        ? latestVal.toFixed(1) + " °C"
        : latestVal.toFixed(1) + "%";

    box.innerHTML =
      '<div class="dm-row-sub dm-chart-summary">共 ' +
      valid.length +
      " 个采样点 · 最新值 " +
      esc(unitLabel) +
      "</div>" +
      '<svg class="dm-chart-svg" viewBox="0 0 ' +
      w +
      " " +
      h +
      '" preserveAspectRatio="none">' +
      '<path fill="none" stroke="#ff6900" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" d="' +
      linePath +
      '" />' +
      "</svg>";
  }

  function renderDrives(drives) {
    var box = $("driveList");
    if (!drives || !drives.available) {
      $("driveCount").textContent = "不可用";
      box.innerHTML = '<p class="dm-empty">未检测到物理块设备或 lsblk 不可用</p>';
      return;
    }
    var items = drives.items || [];
    $("driveCount").textContent = items.length + " 块物理盘";
    if (!items.length) {
      box.innerHTML = '<p class="dm-empty">暂无匹配的物理磁盘</p>';
      return;
    }
    box.innerHTML = items
      .map(function (d) {
        var statusPill = d.standby
          ? '<span class="dm-pill warn">休眠保护中（未唤醒）</span>'
          : d.smartPassed === true
          ? '<span class="dm-pill ok">SMART 正常</span>'
          : d.smartPassed === false
          ? '<span class="dm-pill alert">SMART 告警</span>'
          : '<span class="dm-pill">SMART 未知</span>';
        var tempText = d.temperatureCelsius != null ? d.temperatureCelsius + " °C" : "—";
        var pohText = d.powerOnHours != null ? d.powerOnHours + " 小时" : "—";
        var errText = d.standby
          ? "待机未读取"
          : "重映射 " +
            (d.reallocatedSectors != null ? d.reallocatedSectors : "—") +
            " · 待处理 " +
            (d.pendingSectors != null ? d.pendingSectors : "—") +
            " · CRC " +
            (d.crcErrors != null ? d.crcErrors : "—");
        return (
          '<div class="dm-row-card">' +
          "<div>" +
          '<div class="dm-row-title">' +
          esc(d.device) +
          " · " +
          esc(d.model) +
          "</div>" +
          '<div class="dm-row-sub">容量 ' +
          fmtBytes(d.capacityBytes) +
          (d.serial ? " · 序列号 " + esc(d.serial) : "") +
          "</div>" +
          "</div>" +
          '<div class="dm-stats-inline">' +
          "<span>温度：" +
          esc(tempText) +
          "</span>" +
          "<span>通电：" +
          esc(pohText) +
          "</span>" +
          "<span>" +
          esc(errText) +
          "</span>" +
          statusPill +
          "</div>" +
          "</div>"
        );
      })
      .join("");
  }

  function renderDocker(docker) {
    var box = $("dockerList");
    var badge = $("dockerServiceBadge");
    if (!docker || !docker.available) {
      badge.className = "dm-pill";
      badge.textContent = "Docker 不可用";
      $("dockerCounts").textContent = "运行 — · 退出 —";
      box.innerHTML =
        '<p class="dm-empty">Docker 不可用' +
        (docker && docker.error ? "（" + esc(docker.error) + "）" : "") +
        "</p>";
      return;
    }
    badge.className = "dm-pill ok";
    badge.textContent = "Docker " + (docker.version || "运行中");
    var c = docker.counts || {};
    $("dockerCounts").textContent =
      "运行 " + (c.running || 0) + " · 退出 " + (c.exited || 0) + " · 总计 " + (c.total || 0);

    var list = docker.containers || [];
    if (!list.length) {
      box.innerHTML = '<p class="dm-empty">当前无容器</p>';
      return;
    }
    box.innerHTML = list
      .map(function (item) {
        var statePill =
          item.state === "running"
            ? '<span class="dm-pill ok">运行中</span>'
            : '<span class="dm-pill">已停止 (' + esc(item.state) + ")</span>";
        var sysPill = item.system ? ' <span class="dm-pill warn">系统容器</span>' : "";
        var statsHtml = "";
        if (item.state === "running" && item.stats) {
          statsHtml =
            "<span>CPU " +
            esc(item.stats.cpuPercent || "—") +
            "</span>" +
            "<span>内存 " +
            esc(item.stats.memoryUsage || item.stats.memoryPercent || "—") +
            "</span>" +
            "<span>网络 " +
            esc(item.stats.networkIo || "—") +
            "</span>" +
            "<span>块 I/O " +
            esc(item.stats.blockIo || "—") +
            "</span>" +
            "<span>PIDs " +
            esc(item.stats.pids || "—") +
            "</span>";
        } else {
          statsHtml = '<span class="dm-row-sub">已停止（无实时资源统计）</span>';
        }
        return (
          '<div class="dm-row-card">' +
          "<div>" +
          '<div class="dm-row-title">' +
          esc(item.name) +
          " " +
          statePill +
          sysPill +
          "</div>" +
          '<div class="dm-row-sub">' +
          esc(item.image) +
          (item.status ? " · " + esc(item.status) : "") +
          (item.ports ? " · " + esc(item.ports) : "") +
          "</div>" +
          "</div>" +
          '<div class="dm-stats-inline">' +
          statsHtml +
          "</div>" +
          "</div>"
        );
      })
      .join("");
  }

  function abortSingleControl(control, expectedAbort) {
    if (!control) return;
    control.expectedAbort = Boolean(expectedAbort);
    cancelTimeout(control.timeoutId);
    control.timeoutId = null;
    try {
      if (control.controller) control.controller.abort();
    } catch (_e) {}
    if (control.cancelWait) {
      control.cancelWait(new Error(expectedAbort ? "cancelled" : "timeout"));
    }
  }

  function removeControlFromList(list, control) {
    var idx = list.indexOf(control);
    if (idx >= 0) {
      list.splice(idx, 1);
    }
  }

  function abortLiveInFlight(expectedAbort) {
    var list = liveInFlightControls.slice();
    liveInFlightControls = [];
    for (var i = 0; i < list.length; i++) {
      abortSingleControl(list[i], expectedAbort);
    }
  }

  function abortDetailsInFlight(expectedAbort) {
    var list = detailsInFlightControls.slice();
    detailsInFlightControls = [];
    for (var i = 0; i < list.length; i++) {
      abortSingleControl(list[i], expectedAbort);
    }
  }

  function abortUpsPostInFlight(expectedAbort) {
    if (!upsPostControl) return;
    var current = upsPostControl;
    upsPostControl = null;
    abortSingleControl(current, expectedAbort);
  }

  function fetchLive(force) {
    if (!force && liveInFlightSeq !== null) return Promise.resolve(false);
    var reqSeq = ++liveIssuedSeq;
    liveInFlightSeq = reqSeq;
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    var control = {
      reqSeq: reqSeq,
      controller: controller,
      timeoutId: null,
      expectedAbort: false,
      cancelWait: null,
    };
    liveInFlightControls.push(control);

    return new Promise(function (resolve, reject) {
      control.cancelWait = reject;
      control.timeoutId = scheduleTimeout(function () {
        control.timeoutId = null;
        try {
          if (controller) controller.abort();
        } catch (_e) {}
        reject(new Error("实时状态采样超时"));
      }, LIVE_TIMEOUT_MS);

      var fetchOpts = {
        method: "GET",
        headers: authHeaders(false),
        cache: "no-store",
        credentials: "same-origin",
      };
      if (controller) fetchOpts.signal = controller.signal;

      fetch(resolveApiUrl("live"), fetchOpts)
        .then(function (res) {
          return res.json().then(function (body) {
            resolve({ status: res.status, body: body });
          });
        })
        .catch(reject);
    })
      .then(function (result) {
        cancelTimeout(control.timeoutId);
        control.timeoutId = null;
        removeControlFromList(liveInFlightControls, control);
        if (liveInFlightSeq === reqSeq) liveInFlightSeq = null;
        if (!active || control.expectedAbort || reqSeq <= liveAcceptedSeq || reqSeq <= liveInvalidatedSeq) {
          return false;
        }
        if (result.status !== 200 || !result.body || !result.body.ok) {
          if (reqSeq === liveIssuedSeq) {
            showError((result.body && result.body.error) || "实时状态读取失败");
          }
          return false;
        }
        liveAcceptedSeq = reqSeq;
        if (upsSyncState === "unconfirmed" || upsSyncState === "reconciling") {
          upsSyncState = "idle";
        }
        showError("");
        renderLive(result.body);
        return true;
      })
      .catch(function () {
        cancelTimeout(control.timeoutId);
        control.timeoutId = null;
        removeControlFromList(liveInFlightControls, control);
        if (liveInFlightSeq === reqSeq) liveInFlightSeq = null;
        if (!active || control.expectedAbort || reqSeq !== liveIssuedSeq || reqSeq <= liveInvalidatedSeq) {
          return false;
        }
        showError("无法连接设备管家本地服务");
        return false;
      });
  }

  function fetchDetails(force) {
    if (!force && detailsInFlightSeq !== null) return Promise.resolve();
    var reqSeq = ++detailsIssuedSeq;
    detailsInFlightSeq = reqSeq;
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    var control = {
      reqSeq: reqSeq,
      controller: controller,
      timeoutId: null,
      expectedAbort: false,
      cancelWait: null,
    };
    detailsInFlightControls.push(control);

    return new Promise(function (resolve, reject) {
      control.cancelWait = reject;
      control.timeoutId = scheduleTimeout(function () {
        control.timeoutId = null;
        try {
          if (controller) controller.abort();
        } catch (_e) {}
        reject(new Error("详情采样超时"));
      }, DETAILS_TIMEOUT_MS);

      var fetchOpts = {
        method: "GET",
        headers: authHeaders(false),
        cache: "no-store",
        credentials: "same-origin",
      };
      if (controller) fetchOpts.signal = controller.signal;

      fetch(resolveApiUrl("details"), fetchOpts)
        .then(function (res) {
          return res.json().then(function (body) {
            resolve({ status: res.status, body: body });
          });
        })
        .catch(reject);
    })
      .then(function (result) {
        cancelTimeout(control.timeoutId);
        control.timeoutId = null;
        removeControlFromList(detailsInFlightControls, control);
        if (detailsInFlightSeq === reqSeq) detailsInFlightSeq = null;
        if (!active || control.expectedAbort || reqSeq <= detailsAcceptedSeq) return;
        if (result.status !== 200 || !result.body || !result.body.ok) {
          return;
        }
        detailsAcceptedSeq = reqSeq;
        renderDrives(result.body.drives);
        renderDocker(result.body.docker);
        latestHistoryPoints = (result.body.history && result.body.history.points) || [];
        renderHistoryChart();
      })
      .catch(function () {
        cancelTimeout(control.timeoutId);
        control.timeoutId = null;
        removeControlFromList(detailsInFlightControls, control);
        if (detailsInFlightSeq === reqSeq) detailsInFlightSeq = null;
      });
  }

  function toggleUpsPolicy(enabled) {
    var toggle = $("upsPolicyToggle");
    if (!active) return Promise.resolve();
    if (upsMutating) {
      if (toggle) {
        toggle.checked = lastRenderedUpsPolicy;
      }
      return Promise.resolve();
    }
    upsMutating = true;
    upsSyncState = "submitting";
    var mutationSeq = ++upsMutationSeq;
    if (toggle) {
      toggle.disabled = true;
    }
    if ($("upsPolicyState")) {
      $("upsPolicyState").textContent = "正在提交策略变更…";
    }

    abortLiveInFlight(true);
    liveInvalidatedSeq = liveIssuedSeq;
    liveAcceptedSeq = Math.max(liveAcceptedSeq, liveIssuedSeq);
    liveInFlightSeq = null;

    var controller = typeof AbortController === "function" ? new AbortController() : null;
    var control = {
      reqSeq: mutationSeq,
      controller: controller,
      timeoutId: null,
      expectedAbort: false,
      timedOut: false,
      cancelWait: null,
    };
    upsPostControl = control;

    return new Promise(function (resolve, reject) {
      control.cancelWait = reject;
      control.timeoutId = scheduleTimeout(function () {
        control.timeoutId = null;
        control.timedOut = true;
        try {
          if (controller) controller.abort();
        } catch (_e) {}
        reject(new Error("UPS 策略提交结果待确认，正在同步服务端状态…"));
      }, POLICY_TIMEOUT_MS);

      var fetchOpts = {
        method: "POST",
        headers: Object.assign(authHeaders(true), {
          "Content-Type": "application/json",
        }),
        body: JSON.stringify({
          enabled: Boolean(enabled),
          clientId: clientId,
          clientSeq: mutationSeq,
        }),
        credentials: "same-origin",
      };
      if (controller) fetchOpts.signal = controller.signal;

      fetch(resolveApiUrl("ups/policy"), fetchOpts)
        .then(function (res) {
          return res.json().then(function (body) {
            resolve({ status: res.status, body: body });
          });
        })
        .catch(reject);
    })
      .then(function (result) {
        cancelTimeout(control.timeoutId);
        control.timeoutId = null;
        if (upsPostControl === control) upsPostControl = null;
        if (!active || control.expectedAbort || mutationSeq !== upsMutationSeq) {
          upsMutating = false;
          if (toggle) toggle.disabled = false;
          return;
        }
        if (
          result.status === 200 &&
          result.body &&
          result.body.ok &&
          result.body.applied !== false &&
          result.body.ups &&
          Boolean(result.body.ups.policyEnabled) === Boolean(enabled)
        ) {
          abortLiveInFlight(true);
          liveInvalidatedSeq = liveIssuedSeq;
          liveAcceptedSeq = Math.max(liveAcceptedSeq, liveIssuedSeq);
          liveInFlightSeq = null;
          upsMutating = false;
          upsSyncState = "idle";
          if (toggle) toggle.disabled = false;
          showError("");
          renderUps(result.body.ups);
          fetchLive(true);
          return;
        }
        var errMsg = (result.body && result.body.error) || "更新 UPS 策略失败";
        upsSyncState = "reconciling";
        if ($("upsPolicyState")) {
          $("upsPolicyState").textContent = "策略提交结果待确认，正在向服务端对账…";
        }
        showError(errMsg);
        return fetchLive(true).then(function (reconciled) {
          upsMutating = false;
          if (toggle) toggle.disabled = false;
          if (!active || mutationSeq !== upsMutationSeq) return;
          if (reconciled || upsSyncState === "idle") {
            upsSyncState = "idle";
          } else if (upsSyncState === "reconciling") {
            upsSyncState = "unconfirmed";
            if (toggle) toggle.checked = lastRenderedUpsPolicy;
            if ($("upsPolicyState")) {
              $("upsPolicyState").textContent = "策略状态未确认（对账失败，请点击立即刷新重新同步）";
            }
            showError("UPS 策略状态未确认，请点击「立即刷新」重新同步服务端状态");
          }
        });
      })
      .catch(function (err) {
        cancelTimeout(control.timeoutId);
        control.timeoutId = null;
        if (upsPostControl === control) upsPostControl = null;
        if (!active || control.expectedAbort || mutationSeq !== upsMutationSeq) {
          upsMutating = false;
          if (toggle) toggle.disabled = false;
          return;
        }
        abortLiveInFlight(true);
        liveInvalidatedSeq = liveIssuedSeq;
        liveAcceptedSeq = Math.max(liveAcceptedSeq, liveIssuedSeq);
        liveInFlightSeq = null;
        upsSyncState = "reconciling";
        if ($("upsPolicyState")) {
          $("upsPolicyState").textContent = "策略提交结果待确认，正在向服务端对账…";
        }
        showError(
          control.timedOut && err && err.message
            ? err.message
            : "UPS 策略提交结果待确认，正在同步服务端状态…"
        );
        return fetchLive(true).then(function (reconciled) {
          upsMutating = false;
          if (toggle) toggle.disabled = false;
          if (!active || mutationSeq !== upsMutationSeq) return;
          if (reconciled || upsSyncState === "idle") {
            upsSyncState = "idle";
          } else if (upsSyncState === "reconciling") {
            upsSyncState = "unconfirmed";
            if (toggle) toggle.checked = lastRenderedUpsPolicy;
            if ($("upsPolicyState")) {
              $("upsPolicyState").textContent = "策略状态未确认（对账失败，请点击立即刷新重新同步）";
            }
            showError("UPS 策略状态未确认，请点击「立即刷新」重新同步服务端状态");
          }
        });
      });
  }

  function startPolling() {
    stopPolling();
    if (document.hidden) {
      $("pollBadge").textContent = "后台已暂停轮询";
      $("pollBadge").className = "dm-badge-live paused";
      return;
    }
    $("pollBadge").textContent = "实时采样中 (2s)";
    $("pollBadge").className = "dm-badge-live";
    fetchLive(true);
    fetchDetails(true);
    liveTimer = window.setInterval(function () {
      fetchLive(false);
    }, LIVE_POLL_MS);
    detailsTimer = window.setInterval(function () {
      fetchDetails(false);
    }, DETAILS_POLL_MS);
  }

  function stopPolling() {
    if (liveTimer) {
      window.clearInterval(liveTimer);
      liveTimer = null;
    }
    if (detailsTimer) {
      window.clearInterval(detailsTimer);
      detailsTimer = null;
    }
  }

  function onVisibilityChange() {
    if (document.hidden) {
      stopPolling();
      $("pollBadge").textContent = "后台已暂停轮询";
      $("pollBadge").className = "dm-badge-live paused";
    } else {
      startPolling();
    }
  }
  document.addEventListener("visibilitychange", onVisibilityChange);

  var refreshBtnEl = $("refreshBtn");
  var onRefreshClick = function () {
    fetchLive(true);
    fetchDetails(true);
  };
  refreshBtnEl.addEventListener("click", onRefreshClick);

  var upsToggleInput = $("upsPolicyToggle");
  var onUpsToggleChange = function (e) {
    toggleUpsPolicy(e.target.checked);
  };
  upsToggleInput.addEventListener("change", onUpsToggleChange);

  var historyTabsEl = $("historyTabs");
  var onHistoryTabsClick = function (e) {
    var btn = e.target.closest(".dm-tab");
    if (!btn) return;
    currentHistoryMetric = btn.getAttribute("data-metric") || "cpuPercent";
    var tabs = root.querySelectorAll("#historyTabs .dm-tab");
    for (var i = 0; i < tabs.length; i++) {
      tabs[i].classList.toggle("active", tabs[i] === btn);
    }
    renderHistoryChart();
  };
  historyTabsEl.addEventListener("click", onHistoryTabsClick);

  startPolling();
  return function () {
    active = false;
    stopPolling();
    abortLiveInFlight(true);
    abortDetailsInFlight(true);
    abortUpsPostInFlight(true);
    document.removeEventListener('visibilitychange', onVisibilityChange);
    if (returnLink && onReturnClick && typeof returnLink.removeEventListener === 'function') {
      returnLink.removeEventListener('click', onReturnClick);
    }
    if (refreshBtnEl && typeof refreshBtnEl.removeEventListener === 'function') {
      refreshBtnEl.removeEventListener('click', onRefreshClick);
    }
    if (upsToggleInput && typeof upsToggleInput.removeEventListener === 'function') {
      upsToggleInput.removeEventListener('change', onUpsToggleChange);
    }
    if (historyTabsEl && typeof historyTabsEl.removeEventListener === 'function') {
      historyTabsEl.removeEventListener('click', onHistoryTabsClick);
    }
  };
  }

  globalThis.XiaomiNasPluginUI = globalThis.XiaomiNasPluginUI || {};
  globalThis.XiaomiNasPluginUI.devicemanager = { mount: mount };
  globalThis.DeviceManagerUI = { mount: mount };
})();
