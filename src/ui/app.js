/* ==========================================================================
   Ongojisin Studio Pro — CapCut-Style Studio Frontend Controller
   Real-time SSE + HTML5 Byte-Range Video Player + Live Chromakey Overlay
   ========================================================================== */

(() => {
  "use strict";

  const state = {
    watcher_active: true,
    auto_process: true,
    is_processing: false,
    source: null,
    raw_videos: [],
    highlights: [],
    rendered_clips: [],
    branding: {},
    settings: {},
    output_dir: "",
    dit_report_path: "",
    camera_profile: null,
    dit_verified_count: 0,
    activeMediaPath: "",
    activeClipIndex: -1,
    totalDurationHint: 120,
  };

  // DOM helpers
  const $ = (id) => document.getElementById(id);
  const player = $("studioPlayer");
  const overlayCanvas = $("overlayPreviewCanvas");
  const overlayCtx = overlayCanvas.getContext("2d");
  const waveformCanvas = $("waveformCanvas");

  // ------------------------------------------------------------------------
  // Formatting & Toast Utilities
  // ------------------------------------------------------------------------
  function fmtTime(sec) {
    const s = Math.max(0, Number(sec) || 0);
    const h = Math.floor(s / 3600);
    const m = Math.floor((s % 3600) / 60);
    const rem = (s % 60).toFixed(1).padStart(4, "0");
    return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${rem}`;
  }

  function mediaUrl(filePath) {
    return `/api/media?path=${encodeURIComponent(filePath)}&t=${Date.now()}`;
  }

  function showToast(message, variant = "cyan", durationMs = 4200) {
    const stack = $("toastStack");
    const el = document.createElement("div");
    el.className = `toast ${variant}`;
    const icon =
      variant === "ok" ? "✅" : variant === "err" ? "❌" : variant === "warn" ? "⚠️" : "🎬";
    el.innerHTML = `<span>${icon}</span><span>${escapeHtml(message)}</span>`;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transform = "translateX(20px)";
      el.style.transition = "all 0.2s";
      setTimeout(() => el.remove(), 220);
    }, durationMs);
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function apiPost(url, payload = {}) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok && !data.message && !data.error) {
      throw new Error(`HTTP ${res.status}`);
    }
    return { ok: res.ok, data };
  }

  // ------------------------------------------------------------------------
  // Navigation Rail Tabs
  // ------------------------------------------------------------------------
  function switchTab(tabName) {
    document.querySelectorAll(".rail-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabName);
    });
    document.querySelectorAll(".drawer-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `panel-${tabName}`);
    });
    if (tabName === "history") {
      loadHistoryAndDiagnostics();
    }
  }

  document.querySelectorAll(".rail-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  // ------------------------------------------------------------------------
  // Live Overlay Preview Renderer (supports PNG Alpha & real-time #00FF00 Chromakey!)
  // ------------------------------------------------------------------------
  let cachedOverlayImg = null;

  function refreshOverlayCanvas() {
    const enabled = $("toggleLiveOverlay").checked;
    const b = state.branding || {};
    if (!enabled || !b.overlay_exists || !b.overlay_path) {
      overlayCanvas.classList.add("hidden");
      return;
    }

    const src = mediaUrl(b.overlay_path);
    const img = new Image();
    img.crossOrigin = "anonymous";
    img.onload = () => {
      cachedOverlayImg = img;
      drawOverlayToCanvas(img, Boolean(b.overlay_chromakey_active));
      overlayCanvas.classList.remove("hidden");
    };
    img.onerror = () => {
      overlayCanvas.classList.add("hidden");
    };
    img.src = src;
  }

  function drawOverlayToCanvas(img, applyChroma) {
    const w = Math.min(img.naturalWidth || 1280, 1280);
    const h = Math.min(img.naturalHeight || 720, 720);
    overlayCanvas.width = w;
    overlayCanvas.height = h;
    overlayCtx.clearRect(0, 0, w, h);
    overlayCtx.drawImage(img, 0, 0, w, h);

    if (applyChroma) {
      const frame = overlayCtx.getImageData(0, 0, w, h);
      const px = frame.data;
      for (let i = 0; i < px.length; i += 4) {
        const r = px[i];
        const g = px[i + 1];
        const b = px[i + 2];
        // Real-time green-screen (#00FF00) removal preview
        if (g > 150 && g > r * 1.45 && g > b * 1.45) {
          px[i + 3] = 0;
        }
      }
      overlayCtx.putImageData(frame, 0, 0);
    }
  }

  $("toggleLiveOverlay").addEventListener("change", () => {
    if ($("toggleLiveOverlay").checked && cachedOverlayImg) {
      overlayCanvas.classList.remove("hidden");
    } else if (!$("toggleLiveOverlay").checked) {
      overlayCanvas.classList.add("hidden");
    } else {
      refreshOverlayCanvas();
    }
  });

  // ------------------------------------------------------------------------
  // Built-in HTML5 Studio Video Player
  // ------------------------------------------------------------------------
  function loadVideoInMonitor(filePath, title, badgeText = "PREVIEW", seekToSec = null) {
    if (!filePath) return;
    state.activeMediaPath = filePath;
    $("monitorEmpty").classList.add("hidden");
    $("playerTitle").textContent = title || filePath;
    $("playerBadgeMode").textContent = badgeText;

    const targetUrl = mediaUrl(filePath);
    player.src = targetUrl;
    player.load();
    player.onloadedmetadata = () => {
      $("durationDisplay").textContent = fmtTime(player.duration);
      state.totalDurationHint = Math.max(player.duration || 60, 10);
      renderTimeRuler(state.totalDurationHint);
      if (seekToSec !== null && isFinite(seekToSec)) {
        player.currentTime = Math.min(seekToSec, player.duration || seekToSec);
      }
      player.play().catch(() => {});
    };
    player.onerror = () => {
      showToast(
        "Format video mentah ini mungkin tidak didukung preview browser — klik 'Player OS' untuk memutarnya.",
        "warn"
      );
    };
    refreshOverlayCanvas();
  }

  function updatePlayButtonIcon() {
    $("btnPlayPause").textContent = player.paused ? "▶" : "⏸";
  }

  player.addEventListener("play", updatePlayButtonIcon);
  player.addEventListener("pause", updatePlayButtonIcon);
  player.addEventListener("timeupdate", () => {
    $("timecodeDisplay").textContent = fmtTime(player.currentTime);
    updateMonitorTimecodeText(player.currentTime);
    if (player.duration > 0) {
      const pct = Math.min(100, Math.max(0, (player.currentTime / player.duration) * 100));
      $("timelinePlayhead").style.left = `${pct}%`;
    }
  });

  function fmtSmpte(sec, fps = 30) {
    const s = Math.max(0, Number(sec) || 0);
    const totalFrames = Math.floor(s * fps);
    const ff = totalFrames % fps;
    const totSec = Math.floor(totalFrames / fps);
    const ss = totSec % 60;
    const mm = Math.floor(totSec / 60) % 60;
    const hh = Math.floor(totSec / 3600) % 24;
    return [hh, mm, ss, ff].map((n) => String(n).padStart(2, "0")).join(":");
  }

  function updateMonitorTimecodeText(sec) {
    const tcEl = $("monitorTimecodeHud");
    if (tcEl && !tcEl.classList.contains("hidden")) {
      tcEl.textContent = fmtSmpte(sec, 30);
    }
  }

  function refreshDailiesPreviewHud() {
    const wmEl = $("monitorWatermarkHud");
    const tcEl = $("monitorTimecodeHud");
    const wmOn = $("brandingWmToggle").checked;
    const tcOn = $("brandingTcToggle").checked;

    if (wmOn && $("brandingWmText").value.trim()) {
      wmEl.textContent = $("brandingWmText").value.trim();
      wmEl.style.color = `rgba(255, 255, 255, ${Number($("brandingWmOpacity").value || 0.28)})`;
      wmEl.className = `monitor-watermark pos-${$("brandingWmPos").value || "center"}`;
    } else {
      wmEl.className = "monitor-watermark hidden";
    }

    if (tcOn) {
      tcEl.className = `monitor-tc-hud pos-${$("brandingTcPos").value || "bottom_center"}`;
      updateMonitorTimecodeText(player.currentTime || 0);
    } else {
      tcEl.className = "monitor-tc-hud hidden";
    }
  }

  $("btnPlayPause").addEventListener("click", () => {
    if (!player.src) return;
    if (player.paused) player.play().catch(() => {});
    else player.pause();
  });
  $("btnJumpBack").addEventListener("click", () => {
    if (player.src) player.currentTime = Math.max(0, player.currentTime - 5);
  });
  $("btnJumpFwd").addEventListener("click", () => {
    if (player.src) player.currentTime = Math.min(player.duration || 0, player.currentTime + 5);
  });
  $("volumeSlider").addEventListener("input", (e) => {
    player.volume = Number(e.target.value);
  });
  $("btnExternalPlay").addEventListener("click", async () => {
    if (!state.activeMediaPath) {
      showToast("Belum ada video yang dipilih di monitor.", "warn");
      return;
    }
    await apiPost("/api/open-path", { path: state.activeMediaPath });
  });

  // Spacebar shortcut to play/pause when not typing in inputs
  document.addEventListener("keydown", (e) => {
    if (e.code === "Space" && !["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement.tagName)) {
      e.preventDefault();
      $("btnPlayPause").click();
    }
  });

  // ------------------------------------------------------------------------
  // Rendering Views (Topbar, Media Bin, Clips, Pipeline, Timeline)
  // ------------------------------------------------------------------------
  function renderTopbarStatus() {
    const pill = $("usbPill");
    const pillTxt = $("usbPillText");
    const toggleBtn = $("btnToggleWatcher");
    const exportBtn = $("btnExportNow");

    pill.classList.remove("active", "processing");
    if (state.is_processing) {
      pill.classList.add("processing");
      pillTxt.textContent = "Memproses Produksi...";
      exportBtn.disabled = true;
      $("btnExportText").textContent = "Rendering...";
    } else if (state.watcher_active) {
      pill.classList.add("active");
      pillTxt.textContent = "USB Watcher Aktif";
      toggleBtn.querySelector("span").textContent = "Jeda USB";
      exportBtn.disabled = false;
      $("btnExportText").textContent = "Export .MOV";
    } else {
      pillTxt.textContent = "Watcher Dijeda";
      toggleBtn.querySelector("span").textContent = "Aktifkan USB";
      exportBtn.disabled = false;
      $("btnExportText").textContent = "Export .MOV";
    }

    $("autoProcessToggle").checked = Boolean(state.auto_process);
  }

  function renderMediaBin() {
    const src = state.source;
    const videos = state.raw_videos || [];
    $("railMediaCount").textContent = String(videos.length);

    if (src) {
      const cam = src.camera_profile || state.camera_profile;
      $("headerSourceLabel").textContent = `${src.label} • ${videos.length} Video (${src.total_mb} MB)`;
      $("usbDriveName").textContent = `${src.label}  (${src.path})`;
      $("usbDriveMeta").textContent = `Serial: ${src.serial} • ${videos.length} video • ${src.total_mb} MB`;
      const badges = [];
      if (cam && cam.brand) {
        badges.push(`<span class="tag cyan">🎥 ${escapeHtml(cam.brand)}</span>`);
        if (cam.suggested_color_space) {
          badges.push(`<span class="tag">${escapeHtml(cam.suggested_color_space)}</span>`);
        }
      }
      if (state.dit_verified_count > 0) {
        badges.push(`<span class="tag ok">🛡️ ${state.dit_verified_count}/${videos.length} SHA-256 Verified</span>`);
      }
      $("ditBadgeRow").innerHTML = badges.join("");
    } else {
      $("headerSourceLabel").textContent = "Siap — Colokkan Kartu Kamera / USB";
      $("usbDriveName").textContent = "Menunggu Kartu Kamera / USB...";
      $("usbDriveMeta").textContent = "Colok SD/CFexpress/USB — auto-detect kamera & checksum SHA-256";
      $("ditBadgeRow").innerHTML = "";
    }

    $("btnOpenDitReport").classList.toggle("hidden", !state.dit_report_path);

    const emptyEl = $("mediaEmptyState");
    const gridEl = $("mediaGrid");

    if (!videos.length) {
      emptyEl.classList.remove("hidden");
      gridEl.classList.add("hidden");
      gridEl.innerHTML = "";
      renderTimeline();
      return;
    }

    emptyEl.classList.add("hidden");
    gridEl.classList.remove("hidden");
    gridEl.innerHTML = videos
      .map((v) => {
        const statusLabel =
          v.status === "done"
            ? "Selesai"
            : v.status === "processing"
            ? "Proses..."
            : v.status === "skipped"
            ? "Sudah Ada"
            : v.status === "error"
            ? "Gagal"
            : "Siap";
        const isSel = state.activeMediaPath === v.path ? "selected" : "";
        const roleTag = v.camera_role || "CAM_A";
        const verMark = v.verified ? "🛡️ " : "";
        return `
          <div class="media-card ${isSel}" data-raw-path="${escapeHtml(v.path)}">
            <div class="media-thumb">
              <span class="media-idx">#${String(v.index).padStart(2, "0")}</span>
              <span class="media-ext">${escapeHtml(v.ext.replace(".", ""))}</span>
              <div class="media-thumb-play">▶</div>
              <span class="media-role-pill">${escapeHtml(roleTag)}</span>
              <span class="media-size">${v.size_mb} MB</span>
            </div>
            <div class="media-body">
              <div class="media-name" title="${escapeHtml(v.name)}">${escapeHtml(v.name)}</div>
              <div class="media-sub">
                <span>${escapeHtml(v.created_at.slice(11, 19) || v.created_at)}</span>
                <span class="status-dot-tag ${v.status}">${verMark}${statusLabel}</span>
              </div>
            </div>
          </div>`;
      })
      .join("");

    gridEl.querySelectorAll(".media-card").forEach((card) => {
      card.addEventListener("click", () => {
        const p = card.dataset.rawPath;
        const vid = videos.find((x) => x.path === p);
        if (!vid) return;
        loadVideoInMonitor(vid.path, `RAW #${String(vid.index).padStart(2, "0")} — ${vid.name}`, `${vid.ext.toUpperCase()} • ${vid.size_mb} MB`);
        updateInspectorRaw(vid);
        renderMediaBin();
      });
    });

    renderTimeline();
  }

  function renderClipsList() {
    const clips = state.rendered_clips || [];
    const highlights = state.highlights || [];
    const items = clips.length ? clips : highlights.map((h, i) => ({
      clip_index: i + 1,
      title: h.title,
      start: h.start,
      end: h.end,
      promo_hook: h.promo_hook,
      intro_source: "pending",
      output_path: "",
      file_size_bytes: 0,
      encoder_used: "-",
    }));

    $("railClipsCount").textContent = String(clips.length || highlights.length);
    $("clipsPanelSub").textContent = clips.length
      ? `${clips.length} file .mov selesai dirender`
      : highlights.length
      ? `${highlights.length} highlight terpilih — sedang merender...`
      : "3–5 segmen terbaik siap tayang";

    if (!items.length) {
      $("clipsEmptyState").classList.remove("hidden");
      $("clipCards").classList.add("hidden");
      return;
    }

    $("clipsEmptyState").classList.add("hidden");
    const wrap = $("clipCards");
    wrap.classList.remove("hidden");

    wrap.innerHTML = items
      .map((c) => {
        const sizeMb = c.file_size_bytes ? `${(c.file_size_bytes / (1024 * 1024)).toFixed(2)} MB` : "Rendering...";
        const ready = Boolean(c.output_path);
        const sel = state.activeClipIndex === c.clip_index ? "selected" : "";
        return `
          <div class="clip-card ${sel}" data-clip-idx="${c.clip_index}">
            <div class="clip-card-top">
              <span class="clip-card-title">#${String(c.clip_index).padStart(2, "0")} ${escapeHtml(c.title)}</span>
              <span class="clip-time-pill">${fmtTime(c.start).slice(3, 8)} → ${fmtTime(c.end).slice(3, 8)}</span>
            </div>
            <div class="clip-hook">"${escapeHtml(c.promo_hook)}"</div>
            <div class="clip-card-footer">
              <div class="clip-meta-tags">
                <span class="tag ${ready ? "ok" : "warn"}">${ready ? ".MOV Ready" : "Rendering"}</span>
                <span class="tag cyan">${escapeHtml(c.intro_source || "-")}</span>
                <span class="tag">${sizeMb}</span>
              </div>
              ${
                ready
                  ? `<button class="btn-mini" data-play-clip="${escapeHtml(c.output_path)}">▶ Play</button>`
                  : ""
              }
            </div>
          </div>`;
      })
      .join("");

    wrap.querySelectorAll(".clip-card").forEach((card) => {
      card.addEventListener("click", () => {
        const idx = Number(card.dataset.clipIdx);
        const clip = items.find((x) => x.clip_index === idx);
        if (!clip) return;
        state.activeClipIndex = idx;
        updateInspectorClip(clip);
        if (clip.output_path) {
          loadVideoInMonitor(
            clip.output_path,
            `#${String(clip.clip_index).padStart(2, "0")} ${clip.title}.mov`,
            `FINAL .MOV • ${clip.encoder_used || "H.264"}`
          );
        }
        renderClipsList();
        renderTimeline();
      });
    });
  }

  function updateInspectorRaw(vid) {
    $("inspectorTag").textContent = vid.camera_role || "RAW MEDIA";
    $("inspectorDetails").innerHTML = `
      <div class="inspector-kv"><span>File</span><span>${escapeHtml(vid.name)}</span></div>
      <div class="inspector-kv"><span>Kamera</span><span>${escapeHtml(vid.camera_brand || "Generic")} (${escapeHtml(vid.camera_role || "CAM_A")})</span></div>
      <div class="inspector-kv"><span>Format</span><span>${escapeHtml(vid.ext.toUpperCase())} • ${vid.size_mb} MB</span></div>
      <div class="inspector-kv"><span>DIT Checksum</span><span>${vid.verified ? "🛡️ VERIFIED (" + escapeHtml(vid.checksum || "SHA-256") + "…)" : "Menunggu offload"}</span></div>
      <div class="inspector-kv"><span>Dibuat</span><span>${escapeHtml(vid.created_at)}</span></div>
    `;
  }

  function updateInspectorClip(clip) {
    const sizeMb = clip.file_size_bytes
      ? `${(clip.file_size_bytes / (1024 * 1024)).toFixed(2)} MB`
      : "-";
    $("inspectorTag").textContent = clip.output_path ? "FINAL .MOV" : "AI HIGHLIGHT";
    $("inspectorDetails").innerHTML = `
      <div class="inspector-kv"><span>Judul</span><span>${escapeHtml(clip.title)}</span></div>
      <div class="inspector-kv"><span>Rentang</span><span>${fmtTime(clip.start)} - ${fmtTime(clip.end)}</span></div>
      <div class="inspector-kv"><span>Intro</span><span>${escapeHtml(clip.intro_source || "-")}</span></div>
      <div class="inspector-kv"><span>Encoder</span><span>${escapeHtml(clip.encoder_used || "-")}</span></div>
      <div class="inspector-kv"><span>Ukuran</span><span>${sizeMb}</span></div>
      <div class="inspector-hook"><strong>Promo Hook:</strong><br/>${escapeHtml(clip.promo_hook)}</div>
    `;
  }

  function renderStages(stagesMap, progress, caption) {
    const pct = Math.min(100, Math.max(0, Math.round(Number(progress) || 0)));
    $("progressPct").textContent = `${pct}%`;
    $("progressFill").style.width = `${pct}%`;
    if (caption) $("progressCaption").textContent = caption;

    document.querySelectorAll(".stage-item").forEach((item) => {
      const s = item.dataset.stage;
      const st = (stagesMap && stagesMap[s]) || "pending";
      item.classList.remove("running", "done", "error", "skipped");
      if (st !== "pending") item.classList.add(st);
    });
  }

  function appendConsoleLog(level, message) {
    const body = $("consoleBody");
    const div = document.createElement("div");
    div.className = `log-line log-${level}`;
    div.textContent = message;
    body.appendChild(div);
    while (body.childNodes.length > 220) {
      body.removeChild(body.firstChild);
    }
    body.scrollTop = body.scrollHeight;
  }

  // ------------------------------------------------------------------------
  // Visual Multi-Track Timeline (CapCut Style) + Waveform Canvas
  // ------------------------------------------------------------------------
  function renderTimeRuler(totalSec) {
    const ruler = $("timeRuler");
    const ticks = 8;
    const html = [];
    for (let i = 0; i <= ticks; i++) {
      const t = (totalSec * i) / ticks;
      html.push(`<span>${fmtTime(t).slice(3, 8)}</span>`);
    }
    ruler.innerHTML = html.join("");
  }

  function renderTimeline() {
    const b = state.branding || {};
    const introBlock = $("tlIntroBlock");
    const overlayBlock = $("tlOverlayBlock");

    const hasIntro = b.enable_veo_intro || b.intro_exists;
    introBlock.querySelector("span").textContent = b.enable_veo_intro
      ? `✨ Veo Intro (${b.veo_duration_seconds || 8}s)`
      : b.intro_exists
      ? `🎬 ${b.intro_name}`
      : "🎬 Intro (Opsional)";
    introBlock.style.opacity = hasIntro ? "1" : "0.35";

    overlayBlock.querySelector("span").textContent = b.overlay_exists
      ? `🖼️ ${b.overlay_name} (${b.overlay_chromakey_active ? "Chromakey #00FF00" : "Alpha PNG"})`
      : "🖼️ Overlay Nano Banana (Belum dipasang)";
    overlayBlock.style.opacity = b.overlay_exists ? "1" : "0.35";

    const lane = $("trackHighlights");
    const highlights = state.highlights || [];
    const clips = state.rendered_clips || [];
    const rawVideos = state.raw_videos || [];

    if (highlights.length || clips.length) {
      const items = clips.length ? clips : highlights.map((h, i) => ({ ...h, clip_index: i + 1 }));
      const maxEnd = Math.max(...items.map((x) => Number(x.end) || 0), state.totalDurationHint, 60);
      renderTimeRuler(maxEnd);
      $("timelineSummary").textContent = `${items.length} AI Highlight terpilih • Total durasi ~${fmtTime(maxEnd).slice(3, 8)}`;

      lane.innerHTML = items
        .map((seg) => {
          const leftPct = Math.max(0, (Number(seg.start) / maxEnd) * 100);
          const widthPct = Math.max(6, ((Number(seg.end) - Number(seg.start)) / maxEnd) * 100);
          const active = state.activeClipIndex === seg.clip_index ? "active" : "";
          return `<div class="tl-block tl-highlight ${active}" data-tl-clip="${seg.clip_index}" style="left:${leftPct.toFixed(2)}%; width:${Math.min(widthPct, 100 - leftPct).toFixed(2)}%" title="${escapeHtml(seg.title)} (${fmtTime(seg.start)} - ${fmtTime(seg.end)})">
            <span>#${String(seg.clip_index).padStart(2, "0")} ${escapeHtml(seg.title)}</span>
          </div>`;
        })
        .join("");

      lane.querySelectorAll("[data-tl-clip]").forEach((blk) => {
        blk.addEventListener("click", (e) => {
          e.stopPropagation();
          const idx = Number(blk.dataset.tlClip);
          const clip = items.find((x) => x.clip_index === idx);
          if (!clip) return;
          state.activeClipIndex = idx;
          updateInspectorClip(clip);
          if (clip.output_path) {
            loadVideoInMonitor(clip.output_path, `#${String(idx).padStart(2, "0")} ${clip.title}.mov`, "FINAL .MOV");
          } else if (player.src && isFinite(clip.start)) {
            player.currentTime = clip.start;
          }
          renderTimeline();
        });
      });
    } else if (rawVideos.length) {
      const count = rawVideos.length;
      const sliceW = 100 / count;
      $("timelineSummary").textContent = `${count} klip mentah dari flashdisk (urut kronologis)`;
      renderTimeRuler(state.totalDurationHint);
      lane.innerHTML = rawVideos
        .map((v, i) => {
          const left = i * sliceW;
          const width = Math.max(4, sliceW - 0.8);
          return `<div class="tl-block tl-raw" data-tl-raw="${escapeHtml(v.path)}" style="left:${left.toFixed(2)}%; width:${width.toFixed(2)}%" title="${escapeHtml(v.name)}">
            <span>#${String(v.index).padStart(2, "0")} ${escapeHtml(v.name)}</span>
          </div>`;
        })
        .join("");

      lane.querySelectorAll("[data-tl-raw]").forEach((blk) => {
        blk.addEventListener("click", (e) => {
          e.stopPropagation();
          const vid = rawVideos.find((x) => x.path === blk.dataset.tlRaw);
          if (vid) {
            loadVideoInMonitor(vid.path, `RAW #${String(vid.index).padStart(2, "0")} — ${vid.name}`, vid.ext.toUpperCase());
            updateInspectorRaw(vid);
          }
        });
      });
    } else {
      $("timelineSummary").textContent = "Belum ada klip di timeline";
      renderTimeRuler(120);
      lane.innerHTML = `<div class="tl-empty-hint">Colokkan flashdisk — blok klip video &amp; AI highlight akan tampil di track ini</div>`;
    }

    drawAudioWaveform();
  }

  function drawAudioWaveform() {
    const rect = waveformCanvas.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    waveformCanvas.width = Math.floor(rect.width * window.devicePixelRatio);
    waveformCanvas.height = Math.floor(rect.height * window.devicePixelRatio);
    const ctx = waveformCanvas.getContext("2d");
    const w = waveformCanvas.width;
    const h = waveformCanvas.height;
    ctx.clearRect(0, 0, w, h);

    const hasMedia = (state.raw_videos && state.raw_videos.length > 0) || (state.highlights && state.highlights.length > 0);
    const bars = Math.max(40, Math.floor(rect.width / 4));
    const step = w / bars;
    const mid = h / 2;

    for (let i = 0; i < bars; i++) {
      // Deterministic studio waveform envelope with peaks aligned to highlights
      const norm = i / bars;
      let amp = hasMedia
        ? 0.22 + 0.35 * Math.abs(Math.sin(i * 0.42)) * Math.abs(Math.cos(i * 0.13))
        : 0.08 + 0.05 * Math.abs(Math.sin(i * 0.3));

      if (state.highlights && state.highlights.length) {
        const maxEnd = Math.max(...state.highlights.map((x) => Number(x.end) || 1), 60);
        const sec = norm * maxEnd;
        const inHl = state.highlights.some((seg) => sec >= seg.start && sec <= seg.end);
        if (inHl) amp = Math.min(0.92, amp * 1.9 + 0.25);
      }

      const barH = Math.max(3, amp * (h * 0.78));
      ctx.fillStyle = hasMedia ? "rgba(99, 102, 241, 0.78)" : "rgba(117, 128, 154, 0.22)";
      ctx.fillRect(i * step + 1, mid - barH / 2, Math.max(1.5, step - 2), barH);
    }
  }

  // Click on timeline to scrub playhead
  $("timelineTracks").addEventListener("click", (e) => {
    const rect = $("timelineTracks").getBoundingClientRect();
    const pct = Math.min(1, Math.max(0, (e.clientX - rect.left) / rect.width));
    $("timelinePlayhead").style.left = `${pct * 100}%`;
    if (player.src && player.duration > 0) {
      player.currentTime = pct * player.duration;
    }
  });

  window.addEventListener("resize", drawAudioWaveform);

  // ------------------------------------------------------------------------
  // Branding & Settings Hydration
  // ------------------------------------------------------------------------
  function renderBrandingUI() {
    const b = state.branding || {};
    $("overlayModeTag").textContent = b.overlay_exists
      ? b.overlay_chromakey_active
        ? "Chromakey #00FF00"
        : "PNG Alpha"
      : "Belum ada";
    $("overlayModeTag").className = `tag ${b.overlay_exists ? "ok" : ""}`;

    if (b.overlay_exists && b.overlay_path) {
      $("overlayThumbImg").src = mediaUrl(b.overlay_path);
      $("overlayThumbImg").classList.remove("hidden");
      $("overlayDropPlaceholder").classList.add("hidden");
    } else {
      $("overlayThumbImg").classList.add("hidden");
      $("overlayDropPlaceholder").classList.remove("hidden");
    }

    $("brandingChromakeySelect").value = b.overlay_chromakey_mode || "auto";
    $("introStatusTag").textContent = b.intro_exists ? `${b.intro_name} (${b.intro_size_mb} MB)` : "Belum ada";
    $("introStatusTag").className = `tag ${b.intro_exists ? "ok" : ""}`;
    $("brandingVeoToggle").checked = Boolean(b.enable_veo_intro);
    $("brandingVeoModel").value = b.veo_model || "veo-3.0-generate-001";
    $("brandingVeoPerClip").checked = Boolean(b.veo_per_clip);

    // DIT 3D LUT & Dailies Security controls
    $("brandingLutToggle").checked = Boolean(b.enable_lut);
    const luts = b.available_luts || [];
    const lutSel = $("brandingLutSelect");
    lutSel.innerHTML = luts.length
      ? luts
          .map((l) => `<option value="${escapeHtml(l.path)}">${escapeHtml(l.name)}</option>`)
          .join("")
      : `<option value="">(Belum ada file .cube di assets/luts/)</option>`;
    if (b.lut_path) {
      lutSel.value = b.lut_path;
    }

    $("brandingTcToggle").checked = Boolean(b.enable_timecode_burnin);
    $("brandingTcPos").value = b.timecode_position || "bottom_center";
    $("brandingWmToggle").checked = Boolean(b.enable_watermark);
    $("brandingWmText").value = b.watermark_text || "CONFIDENTIAL — ONGOJISIN STUDIO — CLIENT REVIEW";
    const wmOp = Number(b.watermark_opacity || 0.28);
    $("brandingWmOpacity").value = String(wmOp);
    $("brandingWmOpacityVal").textContent = `${Math.round(wmOp * 100)}%`;
    $("brandingWmPos").value = b.watermark_position || "center";

    refreshOverlayCanvas();
    refreshDailiesPreviewHud();
    renderTimeline();
  }

  function renderSettingsUI() {
    const s = state.settings || {};
    $("setAiProvider").value = s.ai_provider || "auto";
    $("setGeminiKey").value = s.gemini_api_key || "";
    $("setGeminiModel").value = s.gemini_model || "gemini-2.5-flash";
    $("setOpenaiKey").value = s.openai_api_key || "";
    $("setOllamaModel").value = s.ollama_model || "llama3.1:8b";
    $("setWhisperModel").value = s.whisper_model || "small";
    $("setEncoder").value = s.video_encoder || "auto";
    $("setDedupeMode").value = s.dedupe_mode || "content_and_serial";
    $("setCleanupStaging").checked = s.cleanup_staging !== false;

    $("setDitChecksum").checked = s.enable_dit_checksum !== false;
    $("setDitReport").checked = s.generate_dit_report !== false;
    $("setDitArchiveDir").value = s.dit_archive_dir || "";

    $("setCloudSyncDir").value = s.cloud_sync_dir || "";
    $("setTgToken").value = s.telegram_bot_token || "";
    $("setTgChatId").value = s.telegram_chat_id || "";
    $("setTgSendReport").checked = s.telegram_send_report !== false;
    $("setWebhookUrl").value = s.webhook_url || "";
    $("setWaToken").value = s.whatsapp_fonnte_token || "";
    $("setWaTarget").value = s.whatsapp_target || "";
  }

  // Drag & drop + click uploaders for Branding Assets
  function setupAssetDropzone(dropzoneId, inputId, kind) {
    const dz = $(dropzoneId);
    const inp = $(inputId);

    dz.addEventListener("click", () => inp.click());
    dz.addEventListener("dragover", (e) => {
      e.preventDefault();
      dz.classList.add("dragover");
    });
    dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
    dz.addEventListener("drop", async (e) => {
      e.preventDefault();
      dz.classList.remove("dragover");
      const file = e.dataTransfer.files && e.dataTransfer.files[0];
      if (file) await uploadAssetFile(kind, file);
    });
    inp.addEventListener("change", async () => {
      const file = inp.files && inp.files[0];
      if (file) await uploadAssetFile(kind, file);
      inp.value = "";
    });
  }

  async function uploadAssetFile(kind, file) {
    showToast(`Mengunggah ${file.name}...`, "cyan");
    const res = await fetch(
      `/api/assets/upload?kind=${encodeURIComponent(kind)}&filename=${encodeURIComponent(file.name)}`,
      { method: "POST", body: file }
    );
    const data = await res.json();
    if (!res.ok) {
      showToast(data.error || "Gagal mengunggah aset", "err");
      return;
    }
    state.branding = data.branding;
    renderBrandingUI();
    const labelMap = { overlay: "Overlay Nano Banana", intro: "Intro Default", lut: "3D LUT (.cube)" };
    showToast(`Aset ${labelMap[kind] || kind} berhasil dipasang!`, "ok");
  }

  setupAssetDropzone("overlayDropzone", "overlayFileInput", "overlay");
  setupAssetDropzone("introDropzone", "introFileInput", "intro");
  setupAssetDropzone("lutDropzone", "lutFileInput", "lut");

  // Live preview bindings for Dailies Timecode & Watermark HUD
  ["brandingTcToggle", "brandingTcPos", "brandingWmToggle", "brandingWmPos"].forEach((id) => {
    $(id).addEventListener("change", refreshDailiesPreviewHud);
  });
  $("brandingWmText").addEventListener("input", refreshDailiesPreviewHud);
  $("brandingWmOpacity").addEventListener("input", (e) => {
    $("brandingWmOpacityVal").textContent = `${Math.round(Number(e.target.value) * 100)}%`;
    refreshDailiesPreviewHud();
  });

  // Password eye toggles
  document.querySelectorAll("[data-toggle-pw]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const inp = $(btn.dataset.togglePw);
      inp.type = inp.type === "password" ? "text" : "password";
    });
  });

  // ------------------------------------------------------------------------
  // History & Diagnostics Tab
  // ------------------------------------------------------------------------
  async function loadHistoryAndDiagnostics() {
    const [histRes, diagRes] = await Promise.all([
      fetch("/api/history").then((r) => r.json()).catch(() => ({ sessions: [] })),
      fetch("/api/diagnostics").then((r) => r.json()).catch(() => ({ items: [] })),
    ]);

    $("diagList").innerHTML = (diagRes.items || [])
      .map(
        (d) => `
        <div class="diag-row">
          <span class="diag-name">${d.ok ? "🟢" : "🟡"} ${escapeHtml(d.name)}</span>
          <span class="diag-detail" title="${escapeHtml(d.detail)}">${escapeHtml(d.detail)}</span>
        </div>`
      )
      .join("");

    const sessions = histRes.sessions || [];
    if (!sessions.length) {
      $("historyList").innerHTML = `<div class="helper-text">Belum ada sesi produksi tercatat di history.db.</div>`;
      return;
    }
    $("historyList").innerHTML = sessions
      .map(
        (s) => `
        <div class="hist-card">
          <div class="hist-top">
            <span class="hist-id">${escapeHtml(s.session_id)}</span>
            <span class="tag ${s.status === "completed" ? "ok" : "warn"}">${escapeHtml(s.status)}</span>
          </div>
          <div class="hist-meta">${escapeHtml(s.camera_profile || s.device_label)} • ${s.video_count} raw (${s.dit_verified_count || 0} verified) → ${s.clip_count} .mov</div>
          <div class="btn-row-gap" style="margin-top:4px">
            <button class="btn-mini" data-open-dir="${escapeHtml(s.output_dir)}">📂 Folder</button>
            ${
              s.dit_report_path
                ? `<button class="btn-mini" data-open-dir="${escapeHtml(s.dit_report_path)}">📄 DIT Report</button>`
                : ""
            }
          </div>
        </div>`
      )
      .join("");

    $("historyList").querySelectorAll("[data-open-dir]").forEach((btn) => {
      btn.addEventListener("click", () => apiPost("/api/open-path", { path: btn.dataset.openDir }));
    });
  }

  // ------------------------------------------------------------------------
  // Button Actions
  // ------------------------------------------------------------------------
  $("btnToggleWatcher").addEventListener("click", async () => {
    const { data } = await apiPost("/api/usb/toggle");
    state.watcher_active = Boolean(data.watcher_active);
    renderTopbarStatus();
    showToast(state.watcher_active ? "USB Watcher aktif" : "USB Watcher dijeda", "cyan");
  });

  $("autoProcessToggle").addEventListener("change", async (e) => {
    const enabled = e.target.checked;
    await apiPost("/api/usb/autoprocess", { enabled });
    state.auto_process = enabled;
    showToast(
      enabled
        ? "Auto-Proses aktif: colok flashdisk langsung produksi otomatis"
        : "Auto-Proses nonaktif: video tetap muncul di dashboard, klik Export manual",
      "cyan"
    );
  });

  async function doScanUsb() {
    const { data } = await apiPost("/api/usb/scan", { auto_trigger: false });
    if (!data.found) {
      showToast("Tidak ada flashdisk USB yang sedang tercolok.", "warn");
    } else {
      showToast(`Flashdisk ${data.source.label} terdeteksi (${data.source.video_count} video)`, "ok");
    }
  }

  $("btnScanUsb").addEventListener("click", doScanUsb);
  $("btnEmptyScan").addEventListener("click", doScanUsb);

  async function doImportFolder() {
    const { data } = await apiPost("/api/source/pick-folder");
    if (!data.cancelled && data.source) {
      showToast(`Folder '${data.source.label}' dimuat (${data.source.video_count} video)`, "ok");
    }
  }

  $("btnImportFolder").addEventListener("click", doImportFolder);
  $("btnEmptyImport").addEventListener("click", doImportFolder);

  $("btnOpenOutput").addEventListener("click", () =>
    apiPost("/api/open-path", { path: state.output_dir || "" })
  );
  $("btnClipsOpenFolder").addEventListener("click", () =>
    apiPost("/api/open-path", { path: state.output_dir || "" })
  );

  $("btnExportNow").addEventListener("click", async () => {
    const { ok, data } = await apiPost("/api/source/run", { force: false });
    showToast(data.message || (ok ? "Memulai produksi..." : "Tidak bisa memulai"), ok ? "cyan" : "warn");
  });

  $("btnForceRun").addEventListener("click", async () => {
    const { ok, data } = await apiPost("/api/source/run", { force: true });
    showToast(data.message || (ok ? "Memulai proses ulang (Force)..." : "Tidak bisa memulai"), ok ? "cyan" : "warn");
  });

  $("btnPreviewIntro").addEventListener("click", () => {
    const b = state.branding || {};
    if (!b.intro_exists || !b.intro_path) {
      showToast("Belum ada intro default. Upload intro.mp4 / .mov dulu.", "warn");
      return;
    }
    loadVideoInMonitor(b.intro_path, `Intro Default — ${b.intro_name}`, "INTRO PREVIEW");
  });

  $("btnOpenDitReport").addEventListener("click", () => {
    if (state.dit_report_path) {
      apiPost("/api/open-path", { path: state.dit_report_path });
    }
  });

  $("btnSaveBranding").addEventListener("click", async () => {
    const payload = {
      overlay_chromakey: $("brandingChromakeySelect").value,
      enable_veo_intro: $("brandingVeoToggle").checked,
      veo_model: $("brandingVeoModel").value.trim(),
      veo_per_clip: $("brandingVeoPerClip").checked,
      enable_lut: $("brandingLutToggle").checked,
      lut_path: $("brandingLutSelect").value,
      enable_timecode_burnin: $("brandingTcToggle").checked,
      timecode_position: $("brandingTcPos").value,
      enable_watermark: $("brandingWmToggle").checked,
      watermark_text: $("brandingWmText").value.trim(),
      watermark_opacity: Number($("brandingWmOpacity").value || 0.28),
      watermark_position: $("brandingWmPos").value,
    };
    const { ok, data } = await apiPost("/api/settings", payload);
    if (ok) {
      state.branding = data.branding;
      state.settings = data.settings;
      renderBrandingUI();
      showToast("Pengaturan Branding, LUT & Dailies Security tersimpan ke .env!", "ok");
    }
  });

  $("btnPickArchiveDir").addEventListener("click", async () => {
    const { data } = await apiPost("/api/settings/pick-dir", { title: "Pilih Folder Dual-Copy Raw Archive" });
    if (!data.cancelled && data.path) $("setDitArchiveDir").value = data.path;
  });

  $("btnPickCloudDir").addEventListener("click", async () => {
    const { data } = await apiPost("/api/settings/pick-dir", { title: "Pilih Folder Cloud Sync (Google Drive / NAS)" });
    if (!data.cancelled && data.path) $("setCloudSyncDir").value = data.path;
  });

  async function saveSettingsToServer(silent = false) {
    const payload = {
      ai_provider: $("setAiProvider").value,
      gemini_api_key: $("setGeminiKey").value.trim(),
      gemini_model: $("setGeminiModel").value.trim(),
      openai_api_key: $("setOpenaiKey").value.trim(),
      ollama_model: $("setOllamaModel").value.trim(),
      whisper_model: $("setWhisperModel").value,
      video_encoder: $("setEncoder").value,
      dedupe_mode: $("setDedupeMode").value,
      cleanup_staging: $("setCleanupStaging").checked,
      enable_dit_checksum: $("setDitChecksum").checked,
      generate_dit_report: $("setDitReport").checked,
      dit_archive_dir: $("setDitArchiveDir").value.trim(),
      cloud_sync_dir: $("setCloudSyncDir").value.trim(),
      telegram_bot_token: $("setTgToken").value.trim(),
      telegram_chat_id: $("setTgChatId").value.trim(),
      telegram_send_report: $("setTgSendReport").checked,
      webhook_url: $("setWebhookUrl").value.trim(),
      whatsapp_fonnte_token: $("setWaToken").value.trim(),
      whatsapp_target: $("setWaTarget").value.trim(),
    };
    const { ok, data } = await apiPost("/api/settings", payload);
    if (ok) {
      state.settings = data.settings;
      state.branding = data.branding;
      if (!silent) showToast("Pengaturan DIT & Delivery disimpan ke .env & langsung aktif!", "ok");
    }
    return ok;
  }

  $("btnTestNotify").addEventListener("click", async () => {
    await saveSettingsToServer(true);
    showToast("Mengirim test notifikasi...", "cyan");
    const { data } = await apiPost("/api/notify/test");
    const chans = data.channels || [];
    if (!chans.length) {
      showToast("Isi minimal 1 kanal (Cloud Sync / Telegram / Webhook / WhatsApp) terlebih dahulu.", "warn");
      return;
    }
    const okList = chans.filter((c) => c.ok).map((c) => c.channel);
    const failList = chans.filter((c) => !c.ok).map((c) => `${c.channel}: ${c.detail}`);
    if (okList.length) showToast(`Berhasil kirim test ke: ${okList.join(", ")}`, "ok", 5000);
    if (failList.length) showToast(`Gagal: ${failList.join(" | ")}`, "err", 6500);
  });

  $("btnSaveSettings").addEventListener("click", () => saveSettingsToServer(false));

  $("btnRefreshHistory").addEventListener("click", loadHistoryAndDiagnostics);
  $("btnClearLog").addEventListener("click", () => {
    $("consoleBody").innerHTML = "";
  });

  // ------------------------------------------------------------------------
  // Real-Time Server-Sent Events (SSE) Consumer
  // ------------------------------------------------------------------------
  function connectSSE() {
    const es = new EventSource("/api/events");
    es.onmessage = (msg) => {
      try {
        const evt = JSON.parse(msg.data);
        handleSSEEvent(evt);
      } catch (_err) {
        // ignore malformed keepalive
      }
    };
    es.onerror = () => {
      es.close();
      setTimeout(connectSSE, 2000);
    };
  }

  function handleSSEEvent(evt) {
    if (evt.type === "log" && evt.entry) {
      appendConsoleLog(evt.entry.level, evt.entry.message);
      return;
    }
    if (evt.type === "watcher_state") {
      state.watcher_active = Boolean(evt.watcher_active);
      renderTopbarStatus();
      return;
    }
    if (evt.type === "auto_process") {
      state.auto_process = Boolean(evt.auto_process);
      renderTopbarStatus();
      return;
    }
    if (evt.type === "processing_state") {
      state.is_processing = Boolean(evt.is_processing);
      renderTopbarStatus();
      return;
    }
    if (evt.type === "branding_updated") {
      state.branding = evt.branding || {};
      renderBrandingUI();
      return;
    }
    if (evt.type === "usb_populated") {
      state.source = evt.source;
      state.raw_videos = evt.raw_videos || [];
      renderMediaBin();
      switchTab("media");
      showToast(
        `Flashdisk ${evt.source.label} terdeteksi — ${evt.source.video_count} video siap!`,
        "ok",
        5000
      );
      if (state.raw_videos.length > 0 && !state.is_processing) {
        const first = state.raw_videos[0];
        loadVideoInMonitor(first.path, `RAW #01 — ${first.name}`, first.ext.toUpperCase());
        updateInspectorRaw(first);
      }
      return;
    }
    if (evt.type === "pipeline_event" && evt.event) {
      const pe = evt.event;
      if (pe.kind === "session_started") {
        state.output_dir = pe.data.output_dir || state.output_dir;
        state.highlights = [];
        state.rendered_clips = [];
        state.raw_videos.forEach((v) => (v.status = "processing"));
        renderMediaBin();
        renderClipsList();
        renderStages({ "1": "running", "2": "pending", "3": "pending", "4": "pending" }, pe.progress, pe.message);
      } else if (pe.kind === "source_skipped") {
        state.raw_videos.forEach((v) => (v.status = "skipped"));
        renderMediaBin();
        renderStages({ "1": "skipped", "2": "pending", "3": "pending", "4": "pending" }, 100, pe.message);
        showToast(pe.message, "warn", 5500);
      } else if (pe.kind === "stage_update") {
        const currentStages = readCurrentStageMap();
        if (pe.stage >= 1 && pe.stage <= 4) currentStages[String(pe.stage)] = pe.state || "running";
        if (pe.stage === 1 && pe.state === "done" && pe.data) {
          if (pe.data.camera_profile) state.camera_profile = pe.data.camera_profile;
          if (typeof pe.data.dit_verified_count === "number") state.dit_verified_count = pe.data.dit_verified_count;
          const offloads = pe.data.offload_records || [];
          const bySrc = Object.fromEntries(offloads.map((o) => [o.source_file, o]));
          state.raw_videos.forEach((rv) => {
            const m = bySrc[rv.path];
            if (m) {
              rv.verified = Boolean(m.verified);
              rv.checksum = String(m.source_checksum || "").slice(0, 16);
              rv.camera_role = m.camera_role || rv.camera_role;
            }
          });
          renderMediaBin();
        }
        renderStages(currentStages, pe.progress, pe.message);
      } else if (pe.kind === "dit_report_ready") {
        state.dit_report_path = (pe.data && pe.data.dit_report_path) || "";
        renderMediaBin();
        showToast("📄 DIT Offload Report HTML siap dibuka!", "ok");
      } else if (pe.kind === "delivery_completed") {
        showToast(`📡 ${pe.message}`, "cyan", 5500);
      } else if (pe.kind === "highlights_ready") {
        const currentStages = readCurrentStageMap();
        currentStages["2"] = "done";
        state.highlights = pe.data.highlights || [];
        renderStages(currentStages, pe.progress, pe.message);
        renderClipsList();
        renderTimeline();
        showToast(`AI Director menemukan ${state.highlights.length} highlight terbaik!`, "cyan");
      } else if (pe.kind === "clip_rendered") {
        state.rendered_clips.push(pe.data);
        renderClipsList();
        renderTimeline();
        renderStages(readCurrentStageMap(), pe.progress, pe.message);
        appendConsoleLog("SUCCESS", `✔ ${pe.message}`);
        if (state.rendered_clips.length === 1) {
          switchTab("clips");
          loadVideoInMonitor(
            pe.data.output_path,
            `#01 ${pe.data.title}.mov`,
            `FINAL .MOV • ${pe.data.encoder_used}`
          );
          updateInspectorClip(pe.data);
        }
      } else if (pe.kind === "session_completed") {
        state.raw_videos.forEach((v) => (v.status = "done"));
        if (pe.data && pe.data.dit_report_path) state.dit_report_path = pe.data.dit_report_path;
        renderMediaBin();
        renderStages({ "1": "done", "2": "done", "3": "done", "4": "done" }, 100, pe.message);
        appendConsoleLog("SUCCESS", `🎉 ${pe.message}`);
        showToast(pe.message, "ok", 6500);
      } else if (pe.kind === "session_failed") {
        state.raw_videos.forEach((v) => (v.status = "error"));
        renderMediaBin();
        const currentStages = readCurrentStageMap();
        if (pe.stage >= 1 && pe.stage <= 4) currentStages[String(pe.stage)] = "error";
        renderStages(currentStages, 0, pe.message);
        showToast(pe.message, "err", 7000);
      }
    }
  }

  function readCurrentStageMap() {
    const map = {};
    document.querySelectorAll(".stage-item").forEach((el) => {
      const s = el.dataset.stage;
      map[s] = el.classList.contains("done")
        ? "done"
        : el.classList.contains("running")
        ? "running"
        : el.classList.contains("error")
        ? "error"
        : el.classList.contains("skipped")
        ? "skipped"
        : "pending";
    });
    return map;
  }

  // ------------------------------------------------------------------------
  // Bootstrap Initial State
  // ------------------------------------------------------------------------
  async function init() {
    const res = await fetch("/api/state");
    const snap = await res.json();
    Object.assign(state, snap);

    renderTopbarStatus();
    renderMediaBin();
    renderClipsList();
    renderStages(snap.stages, snap.progress, snap.status_text);
    renderBrandingUI();
    renderSettingsUI();

    (snap.logs || []).forEach((l) => appendConsoleLog(l.level, l.message));
    connectSSE();
    setTimeout(drawAudioWaveform, 80);
  }

  init().catch((err) => {
    console.error("Failed to initialize Ongojisin Studio UI:", err);
  });
})();
