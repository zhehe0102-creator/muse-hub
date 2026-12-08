/* ============================================
   Muse Canvas Studio v2 — Retina 矢量高清无限画布引擎
   零模糊屏幕空间投影 · 可拉伸提示词台 · 节点自由缩放 · 并发抽卡 · 便签 · 右键菜单 · 粘贴入图 · 撤销重做
   ============================================ */

const CV_PROMPT_H_STORE = 'muse_cv_prompt_h';
const CV_AUTO_CONCAT_STORE = 'muse_cv_auto_concat';
const CV_PREFS_STORE = 'muse_cv_prefs_v1';

function _loadCanvasPrefs() {
  try {
    const raw = JSON.parse(localStorage.getItem(CV_PREFS_STORE) || 'null');
    return (raw && typeof raw === 'object') ? raw : {};
  } catch (_) {
    return {};
  }
}
const _INIT_CV_PREFS = _loadCanvasPrefs();

const Canvas = {
  _inited: false,
  _loadPromise: null,
  _saveTimer: null,
  _saveSeq: 0,
  _noteUndoTimer: null,
  _pollTimers: new Map(), // nodeId -> timeoutId
  _pollTokens: new Map(), // nodeId -> seq token 防重入

  canvases: [],
  boardId: '',
  title: '默认创意画布',
  viewport: { x: 80, y: 80, zoom: 1.0 },
  nodes: [],
  edges: [],
  selectedIds: new Set(),
  selectedEdgeId: null,
  showMiniMap: Boolean(_INIT_CV_PREFS.showMiniMap),
  _readyAccounts: [],

  // 撤销 / 重做历史栈
  _undoStack: [],
  _redoStack: [],

  // 底部魔法创作台状态（全部持久化记住，刷新页面或切画布绝不重置默认）
  kind: _INIT_CV_PREFS.kind === 'video' ? 'video' : 'image',
  vidEditMode: _INIT_CV_PREFS.vidEditMode === 'video_edit' ? 'video_edit' : 'extend_last_frame',
  img2vidMode: _INIT_CV_PREFS.img2vidMode === 'start_end_frame' ? 'start_end_frame' : 'auto',
  autoConcat: localStorage.getItem(CV_AUTO_CONCAT_STORE) === '1',
  consistencyLock: _INIT_CV_PREFS.consistencyLock !== false,
  autoAttachAnchors: _INIT_CV_PREFS.autoAttachAnchors !== false,
  batchCount: Math.max(1, Math.min(4, Number(_INIT_CV_PREFS.batchCount || 1))),
  _savedAccountId: String(_INIT_CV_PREFS.accountId || ''),
  enhancing: false,
  _serialState: null,        // 一键串行自动连拍状态机 {active, stopped, cards, idx, shotNodes, boardId, failedIdx}

  _savePrefs(patch = {}) {
    try {
      const cur = _loadCanvasPrefs();
      const next = {
        ...cur,
        kind: this.kind,
        vidEditMode: this.vidEditMode,
        img2vidMode: this.img2vidMode,
        consistencyLock: Boolean(this.consistencyLock),
        autoAttachAnchors: Boolean(this.autoAttachAnchors),
        batchCount: this.batchCount,
        showMiniMap: Boolean(this.showMiniMap),
        aspectRatio: $('cvRatioSel')?.value ?? cur.aspectRatio ?? '',
        duration: $('cvDurSel')?.value ?? cur.duration ?? '5',
        accountId: ($('cvAccSel')?.value ?? this._savedAccountId ?? ''),
        lastBoardId: this.boardId || cur.lastBoardId || '',
        ...patch,
      };
      localStorage.setItem(CV_PREFS_STORE, JSON.stringify(next));
    } catch (_) {}
  },

  // 交互状态
  _pan: null,
  _drag: null,
  _resizeNode: null,
  _resizeComposer: null,
  _wire: null,
  _marquee: null,
  _spaceDown: false,
  _rafPending: false,

  DEFAULT_W: 320,
  NOTE_W: 280,

  init() {
    if (this._inited) return;
    this._inited = true;
    const vp = $('cvViewport');
    if (!vp) return;

    // 恢复上次拉伸后的提示词输入框高度 & 全部创作台控件偏好
    const savedH = Number(localStorage.getItem(CV_PROMPT_H_STORE) || 0);
    const pInp = $('cvPromptInput');
    if (pInp && savedH >= 36 && savedH <= 380) {
      pInp.style.height = `${Math.round(savedH)}px`;
      this._syncExpandBtn(savedH);
    }
    const prefs = _loadCanvasPrefs();
    if ($('cvRatioSel') && prefs.aspectRatio !== undefined) $('cvRatioSel').value = String(prefs.aspectRatio);
    if ($('cvDurSel') && prefs.duration) $('cvDurSel').value = String(prefs.duration);
    if ($('cvBatchSel') && prefs.batchCount) $('cvBatchSel').value = String(this.batchCount);
    if ($('cvConsistChk')) $('cvConsistChk').checked = Boolean(this.consistencyLock);
    if ($('cvAutoConcatChk')) $('cvAutoConcatChk').checked = Boolean(this.autoConcat);
    $('cvRatioSel')?.addEventListener('change', () => { this._savePrefs(); this.renderComposerContext(); });
    $('cvDurSel')?.addEventListener('change', () => { this._savePrefs(); this.renderComposerContext(); });
    $('cvAccSel')?.addEventListener('change', () => {
      this._savedAccountId = $('cvAccSel')?.value || '';
      this._savePrefs({ accountId: this._savedAccountId });
    });
    this.setKind(this.kind, true);
    this.setBatchCount(this.batchCount, true);
    this._syncPromptCounter();

    // 顶部可拖拽拉伸把手（自由拉伸提示词高度）
    const handle = $('cvResizeHandle');
    if (handle && pInp) {
      handle.addEventListener('pointerdown', (e) => {
        e.preventDefault();
        this._resizeComposer = {
          startY: e.clientY,
          origH: pInp.getBoundingClientRect().height,
        };
        $('cvComposer')?.classList.add('is-resizing');
        handle.setPointerCapture(e.pointerId);
      });
      handle.addEventListener('dblclick', () => this.togglePromptExpand());
    }

    // 触控板 / 鼠标滚轮统一丝滑引擎（支持 Mac 触控板 & iPad 妙控键盘触控板 120Hz 双指平移 + 无级捏合缩放）
    this._trackpadLatchUntil = 0;
    this._wheelSaveTimer = null;
    this._minimapTimer = null;
    this._gesturePinch = null;
    this._lastPointerScreen = { x: 0, y: 0 };

    const canInnerScroll = (target, dx, dy) => {
      let el = target && target.nodeType === 1 ? target : null;
      while (el && el !== vp && el !== document.body) {
        const st = window.getComputedStyle(el);
        const oy = st.overflowY;
        const ox = st.overflowX;
        const scrollableY = (oy === 'auto' || oy === 'scroll') && el.scrollHeight > el.clientHeight + 2;
        const scrollableX = (ox === 'auto' || ox === 'scroll') && el.scrollWidth > el.clientWidth + 2;
        if (scrollableY && Math.abs(dy) >= Math.abs(dx)) {
          if ((dy < 0 && el.scrollTop > 0) || (dy > 0 && el.scrollTop + el.clientHeight < el.scrollHeight - 1)) {
            return true;
          }
        }
        if (scrollableX && Math.abs(dx) > Math.abs(dy)) {
          if ((dx < 0 && el.scrollLeft > 0) || (dx > 0 && el.scrollLeft + el.clientWidth < el.scrollWidth - 1)) {
            return true;
          }
        }
        el = el.parentElement;
      }
      return false;
    };

    const scheduleWheelSave = () => {
      clearTimeout(this._wheelSaveTimer);
      this._wheelSaveTimer = setTimeout(() => this.scheduleSave(), 260);
    };

    vp.addEventListener('pointermove', (e) => {
      this._lastPointerScreen.x = e.clientX;
      this._lastPointerScreen.y = e.clientY;
    }, { passive: true });

    vp.addEventListener('wheel', (e) => {
      // 允许节点内部长提示词/回复框正常滚动，不抢走内部滚动
      if (!e.ctrlKey && !e.metaKey && canInnerScroll(e.target, e.deltaX, e.deltaY)) {
        return;
      }
      e.preventDefault();
      this.hideContextMenu();

      const rect = vp.getBoundingClientRect();
      const mx = e.clientX - rect.left;
      const my = e.clientY - rect.top;
      const mode = (typeof Platform !== 'undefined' && Platform.inputMode) ? Platform.inputMode : 'auto';

      // 规范化不同设备/浏览器的 delta 像素量
      let dx = e.deltaX;
      let dy = e.deltaY;
      if (e.deltaMode === 1) { dx *= 16; dy *= 16; }
      else if (e.deltaMode === 2) { dx *= rect.width; dy *= rect.height; }

      // 1) 双指捏合缩放（Mac/iPad/Windows 触控板捏合会带 ctrlKey=true）或 ⌘+双指滑动缩放
      if (e.ctrlKey || e.metaKey) {
        // Safari/WKWebView 原生 gesturestart/gesturechange 运行期间不重复处理合成 wheel，防双重放大
        if (this._gesturePinch) return;
        const clampedDy = Math.max(-60, Math.min(60, dy));
        const scale = Math.exp(-clampedDy * 0.011);
        this.zoomAt(this.viewport.zoom * scale, mx, my, true);
        scheduleWheelSave();
        return;
      }

      // 2) 判断走「触控板 2D 丝滑平移」还是「传统鼠标滚轮缩放」
      const now = performance.now();
      let useTrackpadPan = false;
      if (mode === 'trackpad') {
        useTrackpadPan = true;
      } else if (mode === 'mouse') {
        useTrackpadPan = false;
      } else {
        // auto 模式：智能区分触控板（细粒度/含横向分量/非 120 整倍步进）与机械滚轮鼠标
        const isApple = typeof Platform !== 'undefined' && (Platform.info.platform === 'macos' || Platform.info.platform === 'ipados');
        const hasHoriz = Math.abs(dx) > 0.5;
        const isFinePixel = e.deltaMode === 0 && (Math.abs(dy) < 42 || !Number.isInteger(dy) || Math.abs(dy % 120) > 0.1);
        if (hasHoriz || (isApple && isFinePixel) || now < this._trackpadLatchUntil) {
          useTrackpadPan = true;
          this._trackpadLatchUntil = now + 380;
        }
      }

      if (useTrackpadPan) {
        // 触控板双指任意方向 120Hz 丝滑 2D 平移（直接保留浮点精度，零卡顿）
        this.viewport.x -= dx;
        this.viewport.y -= dy;
        this._scheduleViewportFrame();
        scheduleWheelSave();
        return;
      }

      // 3) 键鼠模式：Shift+滚轮横移；普通滚轮无级平滑比例缩放
      if (e.shiftKey) {
        this.viewport.x -= (dx || dy);
        this._scheduleViewportFrame();
        scheduleWheelSave();
        return;
      }
      const clampedDy = Math.max(-180, Math.min(180, dy));
      const scale = Math.exp(-clampedDy * 0.0018);
      this.zoomAt(this.viewport.zoom * scale, mx, my, true);
      scheduleWheelSave();
    }, { passive: false });

    // Apple Safari / macOS WKWebView / iPadOS WKWebView 原生触控板双指捏合手势（无级平滑跟手）
    vp.addEventListener('gesturestart', (e) => {
      e.preventDefault();
      this.hideContextMenu();
      const rect = vp.getBoundingClientRect();
      const cx = (Number.isFinite(e.clientX) && e.clientX > 0) ? e.clientX : this._lastPointerScreen.x;
      const cy = (Number.isFinite(e.clientY) && e.clientY > 0) ? e.clientY : this._lastPointerScreen.y;
      this._gesturePinch = {
        startZoom: this.viewport.zoom,
        mx: Number.isFinite(cx) && cx > 0 ? (cx - rect.left) : rect.width / 2,
        my: Number.isFinite(cy) && cy > 0 ? (cy - rect.top) : rect.height / 2,
      };
    }, { passive: false });

    vp.addEventListener('gesturechange', (e) => {
      e.preventDefault();
      if (!this._gesturePinch) return;
      const rect = vp.getBoundingClientRect();
      const mx = (Number.isFinite(e.clientX) && e.clientX > 0) ? (e.clientX - rect.left) : this._gesturePinch.mx;
      const my = (Number.isFinite(e.clientY) && e.clientY > 0) ? (e.clientY - rect.top) : this._gesturePinch.my;
      this.zoomAt(this._gesturePinch.startZoom * (e.scale || 1), mx, my, true);
    }, { passive: false });

    vp.addEventListener('gestureend', (e) => {
      e.preventDefault();
      this._gesturePinch = null;
      scheduleWheelSave();
    }, { passive: false });

    // 画布触控多指状态（iPad / 安卓平板双指捏合缩放 + 双指平移 + 长按右键菜单）
    this._touchPts = new Map();
    this._pinch = null;
    this._longPressTimer = null;
    const clearLongPress = () => {
      if (this._longPressTimer) {
        clearTimeout(this._longPressTimer);
        this._longPressTimer = null;
      }
    };

    // 画布空白处平移 / Shift 框选 / 平板双指捏合缩放与长按菜单
    vp.addEventListener('pointerdown', (e) => {
      this.hideContextMenu();
      if (e.pointerType === 'touch') {
        this._touchPts.set(e.pointerId, { x: e.clientX, y: e.clientY });
        if (this._touchPts.size === 2) {
          // 进入双指捏合缩放 + 双指平移模式，中断单指拖动、平移样式、框选与长按
          clearLongPress();
          this._pan = null;
          this._drag = null;
          this._marquee = null;
          vp.classList.remove('is-panning');
          const mqEl = $('cvMarquee');
          if (mqEl) mqEl.hidden = true;
          const pts = Array.from(this._touchPts.values());
          const dist = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y) || 1;
          const midX = (pts[0].x + pts[1].x) / 2;
          const midY = (pts[0].y + pts[1].y) / 2;
          const rect = vp.getBoundingClientRect();
          this._pinch = {
            startDist: dist,
            startZoom: this.viewport.zoom,
            lastMidX: midX,
            lastMidY: midY,
            rectLeft: rect.left,
            rectTop: rect.top,
          };
          return;
        }
        if (this._touchPts.size === 1) {
          const sx = e.clientX;
          const sy = e.clientY;
          const nodeEl = e.target.closest('.cv-node');
          const nid = nodeEl ? nodeEl.dataset.nid : null;
          clearLongPress();
          this._longPressTimer = setTimeout(() => {
            this._longPressTimer = null;
            if (this._pinch || this._touchPts.size !== 1) return;
            if (this._drag && this._drag.moved) return;
            this._pan = null;
            this._drag = null;
            if (nid && !this.selectedIds.has(nid)) {
              this.selectedIds = new Set([nid]);
              this.syncSelectionDom();
              this.renderComposerContext();
              this.renderMultiBar();
            }
            this.showContextMenu(sx, sy, nid);
          }, 520);
        }
      }

      if (e.target.closest('.cv-node') || e.target.closest('.cv-empty-guide') || e.target.closest('.cv-edge-hit')) return;
      if (e.button === 1 || (e.button === 0 && !e.shiftKey)) {
        if (e.button === 0 && !this._spaceDown) {
          this.selectedIds.clear();
          this.selectedEdgeId = null;
          this.syncSelectionDom();
          this.renderComposerContext();
          this.renderMultiBar();
        }
        this._pan = { startX: e.clientX, startY: e.clientY, origX: this.viewport.x, origY: this.viewport.y };
        vp.classList.add('is-panning');
        try { vp.setPointerCapture(e.pointerId); } catch (_) {}
      } else if (e.button === 0 && e.shiftKey) {
        this._marquee = { startX: e.clientX, startY: e.clientY };
        const mq = $('cvMarquee');
        if (mq) {
          mq.hidden = false;
          mq.style.left = `${Math.round(e.clientX)}px`;
          mq.style.top = `${Math.round(e.clientY)}px`;
          mq.style.width = '0px';
          mq.style.height = '0px';
        }
        try { vp.setPointerCapture(e.pointerId); } catch (_) {}
      }
    });

    // 右键菜单（节点 & 画布空白处）
    vp.addEventListener('contextmenu', (e) => {
      e.preventDefault();
      const nodeEl = e.target.closest('.cv-node');
      if (nodeEl) {
        const nid = nodeEl.dataset.nid;
        if (!this.selectedIds.has(nid)) {
          this.selectedIds = new Set([nid]);
          this.syncSelectionDom();
          this.renderComposerContext();
          this.renderMultiBar();
        }
        this.showContextMenu(e.clientX, e.clientY, nid);
      } else {
        this.showContextMenu(e.clientX, e.clientY, null);
      }
    });

    window.addEventListener('pointermove', (e) => {
      if (e.pointerType === 'touch' && this._touchPts.has(e.pointerId)) {
        const prev = this._touchPts.get(e.pointerId);
        if (prev && Math.hypot(e.clientX - prev.x, e.clientY - prev.y) > 8) {
          clearLongPress();
        }
        this._touchPts.set(e.pointerId, { x: e.clientX, y: e.clientY });
        if (this._pinch && this._touchPts.size >= 2) {
          const pts = Array.from(this._touchPts.values());
          const dist = Math.hypot(pts[1].x - pts[0].x, pts[1].y - pts[0].y) || 1;
          const midX = (pts[0].x + pts[1].x) / 2;
          const midY = (pts[0].y + pts[1].y) / 2;
          // 先跟随双指中点平移，再按两指距离比以中点为中心缩放
          this.viewport.x = Math.round(this.viewport.x + (midX - this._pinch.lastMidX));
          this.viewport.y = Math.round(this.viewport.y + (midY - this._pinch.lastMidY));
          this._pinch.lastMidX = midX;
          this._pinch.lastMidY = midY;
          const nextZoom = this._pinch.startZoom * (dist / this._pinch.startDist);
          this.zoomAt(nextZoom, midX - this._pinch.rectLeft, midY - this._pinch.rectTop);
          return;
        }
      }
      if (this._resizeComposer) {
        const inp = $('cvPromptInput');
        if (inp) {
          const nextH = Math.max(36, Math.min(380, Math.round(this._resizeComposer.origH + (this._resizeComposer.startY - e.clientY))));
          inp.style.height = `${nextH}px`;
          this._syncExpandBtn(nextH);
        }
        return;
      }
      if (this._pan) {
        this.viewport.x = Math.round(this._pan.origX + (e.clientX - this._pan.startX));
        this.viewport.y = Math.round(this._pan.origY + (e.clientY - this._pan.startY));
        this._scheduleViewportFrame();
        return;
      }
      if (this._resizeNode) {
        const { node, startX, origW } = this._resizeNode;
        const dw = (e.clientX - startX) / this.viewport.zoom;
        if (!this._resizeNode.moved && Math.abs(dw) > 2) {
          this.pushHistory();
          this._resizeNode.moved = true;
        }
        node.w = Math.max(220, Math.min(680, Math.round(origW + dw)));
        const el = document.querySelector(`.cv-node[data-nid="${CSS.escape(node.id)}"]`);
        if (el) this.applyNodeGeometry(el, node);
        this.renderEdges();
        return;
      }
      if (this._drag) {
        const dx = (e.clientX - this._drag.startX) / this.viewport.zoom;
        const dy = (e.clientY - this._drag.startY) / this.viewport.zoom;
        if (!this._drag.moved && (Math.abs(dx) > 2 || Math.abs(dy) > 2)) {
          this.pushHistory();
          this._drag.moved = true;
        }
        if (this._drag.moved) {
          this._drag.items.forEach(it => {
            it.node.x = Math.round(it.origX + dx);
            it.node.y = Math.round(it.origY + dy);
            const el = document.querySelector(`.cv-node[data-nid="${CSS.escape(it.node.id)}"]`);
            if (el) this.applyNodeGeometry(el, it.node);
          });
          this.renderEdges();
        }
        return;
      }
      if (this._wire) {
        this._wire.curSX = e.clientX;
        this._wire.curSY = e.clientY;
        this.renderEdges();
        return;
      }
      if (this._marquee) {
        const x1 = Math.min(this._marquee.startX, e.clientX);
        const y1 = Math.min(this._marquee.startY, e.clientY);
        const w = Math.abs(e.clientX - this._marquee.startX);
        const h = Math.abs(e.clientY - this._marquee.startY);
        const mq = $('cvMarquee');
        if (mq) {
          mq.style.left = `${Math.round(x1)}px`;
          mq.style.top = `${Math.round(y1)}px`;
          mq.style.width = `${Math.round(w)}px`;
          mq.style.height = `${Math.round(h)}px`;
        }
      }
    });

    window.addEventListener('pointerup', (e) => {
      if (e.pointerType === 'touch') {
        clearLongPress();
        this._touchPts.delete(e.pointerId);
        if (this._pinch && this._touchPts.size < 2) {
          this._pinch = null;
          this.scheduleSave();
        }
      }
      if (this._resizeComposer) {
        this._resizeComposer = null;
        $('cvComposer')?.classList.remove('is-resizing');
        const inp = $('cvPromptInput');
        if (inp) {
          const h = Math.round(inp.getBoundingClientRect().height);
          localStorage.setItem(CV_PROMPT_H_STORE, String(h));
          this._syncExpandBtn(h);
        }
      }
      if (this._pan) {
        this._pan = null;
        vp.classList.remove('is-panning');
        this.scheduleSave();
      }
      if (this._resizeNode) {
        const wasResized = this._resizeNode.moved;
        this._resizeNode = null;
        if (wasResized) {
          this.renderMiniMap();
          this.scheduleSave();
        }
      }
      if (this._drag) {
        const wasMoved = this._drag.moved;
        this._drag = null;
        if (wasMoved) {
          this.renderMiniMap();
          this.scheduleSave();
        }
      }
      if (this._wire) {
        const fromId = this._wire.fromId;
        this._wire = null;
        vp.classList.remove('is-wiring');
        const targetNodeEl = document.elementFromPoint(e.clientX, e.clientY)?.closest('.cv-node');
        const toId = targetNodeEl ? targetNodeEl.dataset.nid : '';
        const targetNode = toId ? this.nodes.find(x => x.id === toId) : null;
        if (toId && toId !== fromId && targetNode && targetNode.kind !== 'note') {
          this.pushHistory();
          this.addEdge(fromId, toId, 'link', '关联参考');
          this.selectedIds.add(fromId);
          this.selectedIds.add(toId);
          this.syncSelectionDom();
          this.renderComposerContext();
          this.renderMultiBar();
          this.scheduleSave();
          toast('✓ 已连线并选中多素材，可直接输入提示词融合创作', 'ok');
        } else {
          this.selectedIds = new Set([fromId]);
          this.syncSelectionDom();
          this.renderComposerContext();
          this.renderMultiBar();
          $('cvPromptInput')?.focus();
        }
        this.renderEdges();
      }
      if (this._marquee) {
        const x1 = Math.min(this._marquee.startX, e.clientX);
        const y1 = Math.min(this._marquee.startY, e.clientY);
        const x2 = Math.max(this._marquee.startX, e.clientX);
        const y2 = Math.max(this._marquee.startY, e.clientY);
        this._marquee = null;
        const mq = $('cvMarquee');
        if (mq) mq.hidden = true;
        if (x2 - x1 > 8 || y2 - y1 > 8) {
          this.selectedIds.clear();
          document.querySelectorAll('.cv-node').forEach(el => {
            const r = el.getBoundingClientRect();
            if (r.right >= x1 && r.left <= x2 && r.bottom >= y1 && r.top <= y2) {
              this.selectedIds.add(el.dataset.nid);
            }
          });
          this.syncSelectionDom();
          this.renderComposerContext();
          this.renderMultiBar();
        }
      }
    });

    // 指针意外中断或窗口失焦时兜底释放交互态，防止卡片粘附光标
    const cancelAllPointers = () => {
      clearLongPress();
      this._touchPts.clear();
      this._pinch = null;
      this._gesturePinch = null;
      this._spaceDown = false;
      this._pan = null;
      this._drag = null;
      this._resizeNode = null;
      this._resizeComposer = null;
      if (this._wire) {
        this._wire = null;
        vp.classList.remove('is-wiring');
        this.renderEdges();
      }
      if (this._marquee) {
        this._marquee = null;
        if ($('cvMarquee')) $('cvMarquee').hidden = true;
      }
      vp.classList.remove('is-panning');
      $('cvComposer')?.classList.remove('is-resizing');
    };
    window.addEventListener('pointercancel', cancelAllPointers);
    window.addEventListener('blur', cancelAllPointers);

    // 拖拽本地图片/MP4 直接入画布
    vp.addEventListener('dragover', (e) => {
      if (e.dataTransfer && e.dataTransfer.types && e.dataTransfer.types.includes('Files')) {
        e.preventDefault();
        vp.classList.add('is-drop-over');
      }
    });
    vp.addEventListener('dragleave', (e) => {
      if (e.target === vp) vp.classList.remove('is-drop-over');
    });
    vp.addEventListener('drop', (e) => {
      vp.classList.remove('is-drop-over');
      const files = Array.from((e.dataTransfer && e.dataTransfer.files) || []);
      if (!files.length) return;
      e.preventDefault();
      const pt = this.screenToWorld(e.clientX, e.clientY);
      this.uploadLocalFiles(files, pt.x - this.DEFAULT_W / 2, pt.y - 100);
    });

    // 剪贴板粘贴图片（⌘V / Ctrl+V 直接变高清参考图节点）
    document.addEventListener('paste', (e) => {
      if (State.page !== 'canvas') return;
      const tag = (document.activeElement?.tagName || '').toUpperCase();
      if (['INPUT', 'TEXTAREA', 'SELECT'].includes(tag)) return;
      const items = Array.from((e.clipboardData && e.clipboardData.items) || []);
      const imgFiles = items
        .filter(it => it.type && it.type.startsWith('image/'))
        .map(it => it.getAsFile())
        .filter(Boolean);
      if (imgFiles.length) {
        e.preventDefault();
        this.uploadLocalFiles(imgFiles);
      }
    });

    // 点击空白关闭右键菜单
    document.addEventListener('pointerdown', (e) => {
      if (!e.target.closest('#cvCtxMenu')) this.hideContextMenu();
    });

    // 快捷键（仅画布页生效）
    document.addEventListener('keydown', (e) => {
      if (State.page !== 'canvas') return;
      const inInput = ['INPUT', 'TEXTAREA', 'SELECT'].includes((document.activeElement?.tagName || '').toUpperCase());
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'z' && !inInput) {
        e.preventDefault();
        if (e.shiftKey) this.redo();
        else this.undo();
        return;
      }
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 'a' && !inInput) {
        e.preventDefault();
        this.selectAll();
        return;
      }
      if (e.code === 'Space' && !inInput) {
        this._spaceDown = true;
        vp.classList.add('is-panning');
      }
      if ((e.key === 'Delete' || e.key === 'Backspace') && !inInput) {
        if (this.selectedEdgeId) {
          e.preventDefault();
          this.deleteSelectedEdge();
          return;
        }
        if (this.selectedIds.size) {
          e.preventDefault();
          this.deleteSelectedNodes();
        }
      }
      if (e.key === 'Escape') {
        this.hideContextMenu();
        if (!inInput) {
          this.selectedIds.clear();
          this.selectedEdgeId = null;
          this.syncSelectionDom();
          this.renderComposerContext();
          this.renderMultiBar();
          if ($('cvMediaDrawer')) $('cvMediaDrawer').hidden = true;
        }
      }
    });
    document.addEventListener('keyup', (e) => {
      if (e.code === 'Space') {
        this._spaceDown = false;
        vp.classList.remove('is-panning');
      }
    });

    // 窗口大小变化时更新连线
    window.addEventListener('resize', () => {
      if (State.page === 'canvas') this.renderEdges();
    });

    // 魔法创作条交互：Enter 发送、Shift+Enter 换行、字数统计、原生 resize 同步记忆
    if (pInp) {
      pInp.addEventListener('keydown', (e) => {
        if (e.isComposing || e.keyCode === 229) return;
        if (e.key === 'Enter' && (!e.shiftKey || e.metaKey || e.ctrlKey)) {
          e.preventDefault();
          this.generate();
        }
      });
      pInp.addEventListener('input', () => this._syncPromptCounter());
      pInp.addEventListener('pointerup', () => {
        const h = Math.round(pInp.getBoundingClientRect().height);
        if (h >= 36 && h <= 380) {
          localStorage.setItem(CV_PROMPT_H_STORE, String(h));
          this._syncExpandBtn(h);
        }
      });
    }
  },

  /* ========== 撤销 / 重做 ========== */
  _snapshot() {
    return JSON.stringify({ nodes: this.nodes, edges: this.edges });
  },

  pushHistory() {
    this._undoStack.push(this._snapshot());
    if (this._undoStack.length > 40) this._undoStack.shift();
    this._redoStack = [];
    this._syncHistoryBtns();
  },

  _restoreHistoryState(snap) {
    if (this._noteUndoTimer) {
      clearTimeout(this._noteUndoTimer);
      this._noteUndoTimer = null;
    }
    this.stopAllPolls();
    this.nodes = snap.nodes || [];
    this.edges = snap.edges || [];
    this.selectedIds.clear();
    this.selectedEdgeId = null;
    this.renderAll();
    this._backfillVideoDurations(this.boardId);
    this.nodes.forEach(n => {
      if ((n.status === 'queued' || n.status === 'processing') && n.taskId) {
        this.startPollNode(n.id, n.kind, n.taskId, this.boardId);
      }
    });
    this.scheduleSave();
    this._syncHistoryBtns();
  },

  undo() {
    if (!this._undoStack.length) return;
    this._redoStack.push(this._snapshot());
    this._restoreHistoryState(JSON.parse(this._undoStack.pop()));
    toast('已撤销上一步操作');
  },

  redo() {
    if (!this._redoStack.length) return;
    this._undoStack.push(this._snapshot());
    this._restoreHistoryState(JSON.parse(this._redoStack.pop()));
    toast('已重做操作');
  },

  _syncHistoryBtns() {
    if ($('cvUndoBtn')) $('cvUndoBtn').disabled = !this._undoStack.length;
    if ($('cvRedoBtn')) $('cvRedoBtn').disabled = !this._redoStack.length;
  },

  /* ========== 提示词面板拉伸 & 计数 & Muse 提交前零延迟防雷体检 ========== */
  _syncPromptCounter() {
    const inp = $('cvPromptInput');
    const cnt = $('cvPromptCount');
    const clr = $('cvPromptClear');
    const len = inp ? inp.value.length : 0;
    if (cnt) cnt.textContent = len ? `${len} 字` : '';
    if (clr) clr.hidden = len === 0;
    this._lintPromptDraft();
  },

  _lintPromptDraft() {
    const bar = $('cvLintBar');
    const inp = $('cvPromptInput');
    if (!bar || !inp) return;
    const text = (inp.value || '').trim();
    if (!text || text.length < 6) {
      bar.hidden = true;
      bar.innerHTML = '';
      return;
    }
    const issues = [];
    const parents = this.getSelectedReadyNodes();
    const hasAnyRef = parents.length > 0 || (this.autoAttachAnchors && this.getAnchorNodes().length > 0);

    // 1. 检测无参考素材却写入“参考图/原片/PNG”导致 Muse 暂停反问
    if (!hasAnyRef && /(?:参考(?:我)?上传|原片|首帧\s*png|基于(?:该|上述|我上传的)(?:图片|原图|视频))/i.test(text)) {
      issues.push('当前未选中参考素材或锚点，正文却提及“上传的原图/原片”，易触发 Muse 暂停反问');
    }

    if (this.kind === 'video') {
      // 2. 检测超单段 10 秒的冲突时长/帧数
      const mDur = text.match(/(\d+(?:\.\d+)?)\s*(?:秒|s\b|sec)/i);
      if (mDur && Number(mDur[1]) > 11) {
        issues.push(`正文写了 ${mDur[1]} 秒，但 Muse 单段上限 10 秒（建议拆成多镜头串行连拍）`);
      }
      // 3. 检测运镜互相打架
      const hasStatic = /(?:固定机位|静止镜头|三脚架固定|机位不动|static camera)/i.test(text);
      const hasMove = /(?:推进|拉远|环绕|跟拍|摇镜|平移|dolly|orbit|tracking|pan)/i.test(text);
      if (hasStatic && hasMove) {
        issues.push('同时写了“固定机位”和“推/拉/摇/移/环绕”运镜，易导致画面抽搐');
      } else if (/(?:匀速|平稳|稳定器|smooth)/i.test(text) && /(?:手持晃动|剧烈抖动|shaky)/i.test(text)) {
        issues.push('“匀速平稳”与“手持晃动”运镜指令冲突，建议只保留一条主运镜');
      }
    }

    if (!issues.length) {
      bar.hidden = true;
      bar.innerHTML = '';
      return;
    }
    bar.hidden = false;
    bar.innerHTML = `
      <span>⚠️ 防雷提醒：${esc(issues[0])}${issues.length > 1 ? `（另有 ${issues.length - 1} 项）` : ''}</span>
      <span class="cv-lint-actions">
        <button type="button" class="btn-primary btn-xs" onclick="Canvas.enhancePrompt()" title="调用 AI 导演一键消除冲突并重写为稳出片版本">✨ 一键消冲突</button>
        <button type="button" class="btn-ghost btn-xs" onclick="$('cvLintBar').hidden=true" title="忽略提示">×</button>
      </span>`;
  },

  _syncExpandBtn(h) {
    const btn = $('cvExpandPromptBtn');
    if (!btn) return;
    const expanded = h >= 110;
    btn.textContent = expanded ? '⤡ 收起' : '⤢ 展开';
    btn.title = expanded ? '恢复紧凑单行高度' : '展开大提示词编辑区（也可拖拽顶部横条自由拉伸）';
  },

  togglePromptExpand() {
    const inp = $('cvPromptInput');
    if (!inp) return;
    const curH = inp.getBoundingClientRect().height;
    const nextH = curH >= 110 ? 40 : 180;
    inp.style.height = `${nextH}px`;
    localStorage.setItem(CV_PROMPT_H_STORE, String(nextH));
    this._syncExpandBtn(nextH);
    inp.focus();
  },

  clearPromptInput() {
    const inp = $('cvPromptInput');
    if (inp) {
      inp.value = '';
      inp.focus();
    }
    this._syncPromptCounter();
  },

  /* ========== 项目加载与多画布切换 ========== */
  async load() {
    this.init();
    if (this._loadPromise) return this._loadPromise;
    this._loadPromise = (async () => {
      try {
        const d = await api('/admin/canvases');
        this.canvases = Array.isArray(d.canvases) ? d.canvases : [];
        if (!this.canvases.length) {
          const created = await api('/admin/canvases', {
            method: 'POST',
            body: JSON.stringify({ title: '默认创意画布' }),
          });
          this.canvases = [{ id: created.id, title: created.title, node_count: 0 }];
        }
        const lastSavedBoard = _loadCanvasPrefs().lastBoardId || '';
        const targetId = (this.boardId && this.canvases.some(c => c.id === this.boardId))
          ? this.boardId
          : (lastSavedBoard && this.canvases.some(c => c.id === lastSavedBoard)
            ? lastSavedBoard
            : this.canvases[0].id);
        this.renderProjectSelect(targetId);
        await this.openBoard(targetId);
        this.loadReadyAccounts();
      } catch (e) {
        toast('加载画布失败：' + e.message, 'bad');
      } finally {
        this._loadPromise = null;
      }
    })();
    return this._loadPromise;
  },

  onLeave() {
    this.hideContextMenu();
    if (this._wheelSaveTimer) {
      clearTimeout(this._wheelSaveTimer);
      this._wheelSaveTimer = null;
    }
    if (this._minimapTimer) {
      clearTimeout(this._minimapTimer);
      this._minimapTimer = null;
    }
    if (this._noteUndoTimer) {
      clearTimeout(this._noteUndoTimer);
      this._noteUndoTimer = null;
    }
    if (this._batchRunner && this._batchRunner.active) {
      this._batchRunner.stopped = true;
      this._batchRunner.active = false;
      if (typeof this.renderBatchPill === 'function') this.renderBatchPill();
    }
    if (this._serialState && this._serialState.active) {
      this._serialState.stopped = true;
      this._serialState.active = false;
      if (typeof this._renderSerialPill === 'function') this._renderSerialPill();
    }
    if (this._saveTimer) {
      clearTimeout(this._saveTimer);
      this._saveTimer = null;
      this.saveNow();
    }
    this.stopAllPolls();
  },

  async loadReadyAccounts() {
    const sel = $('cvAccSel');
    if (!sel) return;
    try {
      const d = await api('/admin/accounts/health-summary');
      const list = Array.isArray(d.ready_api_accounts) ? d.ready_api_accounts : [];
      this._readyAccounts = list;
      const cur = sel.value || this._savedAccountId || '';
      sel.innerHTML = `<option value="">⚡ 自动 (${list.length}号)</option>` + list.map(a => {
        const tag = a.remark ? `${a.remark}` : (a.label || a.id);
        return `<option value="${esc(a.id)}" ${a.id === cur ? 'selected' : ''}>${esc(tag.slice(0, 14))}</option>`;
      }).join('');
      if (cur && list.some(a => a.id === cur)) sel.value = cur;
    } catch (e) {}
  },

  renderProjectSelect(activeId) {
    const sel = $('cvProjectSel');
    if (!sel) return;
    sel.innerHTML = this.canvases.map(c => {
      const cnt = (c.id === this.boardId) ? this.nodes.length : (c.node_count || 0);
      return `<option value="${esc(c.id)}" ${c.id === activeId ? 'selected' : ''}>${esc(c.title)} (${cnt})</option>`;
    }).join('');
  },

  _syncBoardNodeCount() {
    const cur = this.canvases.find(c => c.id === this.boardId);
    if (cur) cur.node_count = this.nodes.length;
    const sel = $('cvProjectSel');
    if (!sel) return;
    const opt = sel.querySelector(`option[value="${CSS.escape(this.boardId)}"]`);
    if (opt) opt.textContent = `${this.title} (${this.nodes.length})`;
  },

  async openBoard(cid) {
    const openSeq = (this._boardOpenSeq = (this._boardOpenSeq || 0) + 1);
    if (this._wheelSaveTimer) { clearTimeout(this._wheelSaveTimer); this._wheelSaveTimer = null; }
    if (this._minimapTimer) { clearTimeout(this._minimapTimer); this._minimapTimer = null; }
    if (this._noteUndoTimer) { clearTimeout(this._noteUndoTimer); this._noteUndoTimer = null; }
    // 切换画布前先冲刷未落盘的防抖改动，防止丢数据或跨板覆写
    if (this._saveTimer) {
      clearTimeout(this._saveTimer);
      this._saveTimer = null;
      if (this.boardId && this.boardId !== cid) {
        await this.saveNow();
      }
    }
    let board;
    try {
      board = await api(`/admin/canvases/${encodeURIComponent(cid)}`);
    } catch (e) {
      if (this._boardOpenSeq !== openSeq) return;
      if ($('cvProjectSel') && this.boardId) $('cvProjectSel').value = this.boardId;
      toast('切换画布失败：' + e.message, 'bad');
      return;
    }
    if (this._boardOpenSeq !== openSeq) return;
    this.stopAllPolls();
    this.boardId = board.id;
    this._savePrefs({ lastBoardId: board.id });
    this.title = board.title || '未命名画布';
    this.viewport = board.viewport || { x: 80, y: 80, zoom: 1.0 };
    this.nodes = Array.isArray(board.nodes) ? board.nodes : [];
    this.edges = Array.isArray(board.edges) ? board.edges : [];
    this.selectedIds.clear();
    this.selectedEdgeId = null;
    this._undoStack = [];
    this._redoStack = [];
    this._syncHistoryBtns();
    this.renderAll();
    this._backfillVideoDurations(this.boardId);
    this.nodes.forEach(n => {
      if ((n.status === 'queued' || n.status === 'processing') && n.taskId) {
        this.startPollNode(n.id, n.kind, n.taskId, this.boardId);
      }
    });
    if (typeof PromptStudio !== 'undefined') {
      if (PromptStudio.isOpen && PromptStudio.onBoardChanged) {
        PromptStudio.onBoardChanged(this.boardId);
      } else if (!PromptStudio.isOpen && localStorage.getItem('muse_ps_was_open') === '1' && PromptStudio.open) {
        PromptStudio.open({ forceResume: true });
      }
    }
  },

  async _backfillVideoDurations(originBoardId) {
    const targets = this.nodes.filter(n => n.kind === 'video' && n.status === 'completed' && n.filename && (!n.duration || n.isMerged));
    if (!targets.length) return;
    try {
      const r = await api('/admin/media/probe', {
        method: 'POST',
        body: JSON.stringify({ names: targets.map(n => n.filename) }),
      });
      if (this.boardId !== originBoardId) return;
      const durs = r.durations || {};
      let changed = false;
      targets.forEach(n => {
        const real = Math.round(Number(durs[n.filename] || 0));
        if (real > 0 && Number(n.duration || 0) !== real) {
          n.duration = real;
          changed = true;
        }
      });
      if (changed) {
        this.renderNodes();
      }
    } catch (_) {}
  },

  _openTextPromptModal({ title, label, defaultValue = '', placeholder = '', okText = '确定' }) {
    return new Promise((resolve) => {
      let done = false;
      const finish = (v) => { if (!done) { done = true; resolve(v); } };
      openModal({
        title,
        body: `
          <div class="form-group">
            <label>${esc(label)}</label>
            <input type="text" id="cvNameModalInput" value="${esc(defaultValue)}" placeholder="${esc(placeholder)}" autocomplete="off">
          </div>`,
        footer: `
          <button type="button" class="btn-ghost" data-no>取消</button>
          <button type="button" class="btn-primary" data-yes>${esc(okText)}</button>`,
        onMount(ov, closeFn) {
          const inp = ov.querySelector('#cvNameModalInput');
          const submit = () => {
            const val = (inp.value || '').trim();
            finish(val || null);
            closeFn();
          };
          ov.querySelector('[data-no]').onclick = () => { finish(null); closeFn(); };
          ov.querySelector('[data-yes]').onclick = submit;
          inp.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); submit(); } };
          setTimeout(() => { inp.focus(); inp.select(); }, 30);
        },
        onClose() { finish(null); },
      });
    });
  },

  async createBoard() {
    const name = await this._openTextPromptModal({
      title: '新建创意画布',
      label: '画布名称',
      defaultValue: `创意画布 ${this.canvases.length + 1}`,
      placeholder: '例如：产品主视觉分镜 / 角色设定集',
      okText: '立即创建',
    });
    if (!name) return;
    try {
      const b = await api('/admin/canvases', {
        method: 'POST',
        body: JSON.stringify({ title: name }),
      });
      const d = await api('/admin/canvases');
      this.canvases = Array.isArray(d.canvases) ? d.canvases : [];
      this.renderProjectSelect(b.id);
      await this.openBoard(b.id);
      toast('✓ 已创建新画布', 'ok');
    } catch (e) {
      toast('创建失败：' + e.message, 'bad');
    }
  },

  async renameBoard() {
    if (!this.boardId) return;
    const name = await this._openTextPromptModal({
      title: '重命名当前画布',
      label: '新名称',
      defaultValue: this.title,
      okText: '保存名称',
    });
    if (!name) return;
    this.title = name;
    await this.saveNow();
    const d = await api('/admin/canvases');
    this.canvases = d.canvases || [];
    this.renderProjectSelect(this.boardId);
    toast('✓ 已重命名', 'ok');
  },

  async deleteBoard() {
    if (!this.boardId) return;
    if (!await confirmDialog(`确定删除画布「${this.title}」吗？（不会删除已生成的媒体文件）`, { danger: true, title: '删除画布' })) return;
    try {
      clearTimeout(this._saveTimer);
      this._saveTimer = null;
      this.stopAllPolls();
      const delId = this.boardId;
      await api(`/admin/canvases/${encodeURIComponent(delId)}`, { method: 'DELETE' });
      try {
        if (typeof this._batchProjKey === 'function') localStorage.removeItem(this._batchProjKey(delId));
      } catch (_) {}
      this.boardId = '';
      await this.load();
      toast('已删除画布', 'ok');
    } catch (e) {
      toast('删除失败：' + e.message, 'bad');
    }
  },

  scheduleSave() {
    clearTimeout(this._saveTimer);
    this._saveTimer = setTimeout(() => {
      this._saveTimer = null;
      this.saveNow();
    }, 700);
  },

  async saveNow() {
    const targetId = this.boardId;
    if (!targetId) return;
    const seq = ++this._saveSeq;
    const body = JSON.stringify({
      title: this.title,
      viewport: this.viewport,
      nodes: this.nodes,
      edges: this.edges,
    });
    try {
      if (this._saveInFlight) {
        await this._saveInFlight.catch(() => {});
        if (seq !== this._saveSeq || this.boardId !== targetId) return;
      }
      const p = api(`/admin/canvases/${encodeURIComponent(targetId)}`, { method: 'PUT', body });
      this._saveInFlight = p;
      await p;
    } catch (e) {
    } finally {
      if (this._saveSeq === seq) this._saveInFlight = null;
    }
  },

  /* ========== Retina 物理像素屏幕坐标投影（彻底零模糊） ========== */
  screenToWorld(sx, sy) {
    const vp = $('cvViewport');
    const rect = vp ? vp.getBoundingClientRect() : { left: 0, top: 0 };
    return {
      x: (sx - rect.left - this.viewport.x) / this.viewport.zoom,
      y: (sy - rect.top - this.viewport.y) / this.viewport.zoom,
    };
  },

  applyNodeGeometry(el, node) {
    const z = this.viewport.zoom;
    const wBase = node.w || (node.kind === 'note' ? this.NOTE_W : this.DEFAULT_W);
    const sx = node.x * z + this.viewport.x;
    const sy = node.y * z + this.viewport.y;
    const sw = Math.max(96, Math.round(wBase * z));
    // GPU 硬件加速 translate3d（零回流，Mac / iPad Pro 120Hz 触控板丝滑平移缩放）
    el.style.transform = `translate3d(${sx.toFixed(1)}px, ${sy.toFixed(1)}px, 0)`;
    el.style.width = `${sw}px`;
    el.classList.toggle('is-compact', z < 0.65);
  },

  _scheduleViewportFrame() {
    if (this._rafPending) return;
    this._rafPending = true;
    requestAnimationFrame(() => {
      this._rafPending = false;
      this.applyViewport(true);
    });
  },

  _scheduleMiniMap() {
    const mm = $('cvMiniMap');
    if (!mm || mm.hidden) return;
    if (this._minimapTimer) return;
    this._minimapTimer = setTimeout(() => {
      this._minimapTimer = null;
      this.renderMiniMap();
    }, 80);
  },

  applyViewport(throttleMiniMap = false) {
    const page = $('page-canvas');
    const z = this.viewport.zoom;
    if (page) {
      const step = Math.max(14, Math.round(24 * z));
      page.style.backgroundSize = `${step}px ${step}px`;
      page.style.backgroundPosition = `${this.viewport.x.toFixed(1)}px ${this.viewport.y.toFixed(1)}px`;
    }
    if ($('cvZoomTxt')) $('cvZoomTxt').textContent = `${Math.round(z * 100)}%`;

    const nodeMap = new Map(this.nodes.map(n => [n.id, n]));
    document.querySelectorAll('.cv-node').forEach(el => {
      const n = nodeMap.get(el.dataset.nid);
      if (n) this.applyNodeGeometry(el, n);
    });
    this.renderEdges();
    if (throttleMiniMap) this._scheduleMiniMap();
    else this.renderMiniMap();
  },

  zoomAt(nextZoom, mx, my, deferSave = false) {
    const clamped = Math.max(0.35, Math.min(2.0, nextZoom));
    const ratio = clamped / this.viewport.zoom;
    this.viewport.x = mx - (mx - this.viewport.x) * ratio;
    this.viewport.y = my - (my - this.viewport.y) * ratio;
    this.viewport.zoom = clamped;
    this._scheduleViewportFrame();
    if (!deferSave) this.scheduleSave();
  },

  zoomStep(delta) {
    const vp = $('cvViewport');
    const rect = vp ? vp.getBoundingClientRect() : { width: 1200, height: 800 };
    this.zoomAt(this.viewport.zoom + delta, rect.width / 2, rect.height / 2);
  },

  resetZoom() {
    const vp = $('cvViewport');
    const rect = vp ? vp.getBoundingClientRect() : { width: 1200, height: 800 };
    this.zoomAt(1.0, rect.width / 2, rect.height / 2);
  },

  fitView() {
    const vp = $('cvViewport');
    if (!vp || !this.nodes.length) {
      this.viewport = { x: 80, y: 80, zoom: 1.0 };
      this.applyViewport();
      return;
    }
    const rect = vp.getBoundingClientRect();
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    this.nodes.forEach(n => {
      const sz = this._measureNodeWorldSize(n);
      minX = Math.min(minX, n.x);
      minY = Math.min(minY, n.y);
      maxX = Math.max(maxX, n.x + sz.w);
      maxY = Math.max(maxY, n.y + sz.h);
    });
    const padX = 80;
    const padTop = 82;
    const padBot = 240;
    const availW = Math.max(360, rect.width - padX * 2);
    const availH = Math.max(240, rect.height - padTop - padBot);
    const bw = Math.max(320, maxX - minX);
    const bh = Math.max(260, maxY - minY);
    const zoom = Math.max(0.4, Math.min(1.05, Math.min(availW / bw, availH / bh)));
    this.viewport.zoom = zoom;
    this.viewport.x = Math.round(padX + (availW - bw * zoom) / 2 - minX * zoom);
    this.viewport.y = Math.round(padTop + (availH - bh * zoom) / 2 - minY * zoom);
    this.applyViewport();
    this.scheduleSave();
  },

  /* ========== 渲染：节点 + 屏幕坐标 SVG 血缘连线 + 多选条 + 创作台 ========== */
  renderAll() {
    this.renderNodes();
    this.applyViewport();
    this.renderComposerContext();
    this.renderMultiBar();
    this.updateQueueBadge();
    if (this.renderBatchPill) this.renderBatchPill();
    this._syncBoardNodeCount();
    if ($('cvEmptyGuide')) $('cvEmptyGuide').hidden = this.nodes.length > 0;
  },

  renderNodes() {
    const box = $('cvNodesLayer');
    if (!box) return;
    box.innerHTML = this.nodes.map(n => this._nodeHtml(n)).join('');
    box.querySelectorAll('.cv-node').forEach(el => {
      const nid = el.dataset.nid;
      const node = this.nodes.find(x => x.id === nid);
      if (node) this.applyNodeGeometry(el, node);

      el.addEventListener('pointerdown', (e) => {
        if (e.target.closest('button, a, video, input, textarea, .cv-node-resize, .cv-port, .cv-node-prompt')) return;
        e.stopPropagation();
        this.hideContextMenu();
        if (e.shiftKey || e.metaKey || e.ctrlKey) {
          if (this.selectedIds.has(nid)) this.selectedIds.delete(nid);
          else this.selectedIds.add(nid);
        } else if (!this.selectedIds.has(nid)) {
          this.selectedIds = new Set([nid]);
        }
        this.selectedEdgeId = null;
        this.syncSelectionDom();
        this.renderComposerContext();
        this.renderMultiBar();
        const items = Array.from(this.selectedIds)
          .map(id => this.nodes.find(x => x.id === id))
          .filter(Boolean)
          .map(nd => ({ node: nd, origX: nd.x, origY: nd.y }));
        this._drag = { startX: e.clientX, startY: e.clientY, items, moved: false };
      });

      const resizeEl = el.querySelector('.cv-node-resize');
      if (resizeEl && node) {
        resizeEl.addEventListener('pointerdown', (e) => {
          e.stopPropagation();
          e.preventDefault();
          this._resizeNode = {
            node,
            startX: e.clientX,
            origW: node.w || (node.kind === 'note' ? this.NOTE_W : this.DEFAULT_W),
            moved: false,
          };
        });
      }

      const outPort = el.querySelector('.cv-port.out');
      if (outPort) {
        outPort.addEventListener('pointerdown', (e) => {
          e.stopPropagation();
          this._wire = { fromId: nid, curSX: e.clientX, curSY: e.clientY };
          $('cvViewport')?.classList.add('is-wiring');
        });
      }

      // 图片或视频加载完真实高度后重算精确连线
      const img = el.querySelector('img');
      if (img) img.addEventListener('load', () => this.renderEdges());
      const vid = el.querySelector('video');
      if (vid) {
        vid.addEventListener('loadedmetadata', () => this.renderEdges());
        el.addEventListener('mouseenter', () => { vid.play().catch(() => {}); });
        el.addEventListener('mouseleave', () => { if (!this.selectedIds.has(nid)) vid.pause(); });
      }
    });
  },

  _nodeHtml(n) {
    const isSel = this.selectedIds.has(n.id);
    if (n.kind === 'note') {
      return `
        <div class="cv-node kind-note ${isSel ? 'is-selected' : ''}" data-nid="${esc(n.id)}">
          <div class="cv-node-float-bar">
            <button type="button" class="cv-nbtn" onclick="Canvas.fillPromptFromNode(${escJsAttr(n.id)})" title="填入底部提示词框">↩ 填词</button>
            <button type="button" class="cv-nbtn" onclick="Canvas.copyNodePrompt(${escJsAttr(n.id)})">📋 复制</button>
            <button type="button" class="cv-nbtn danger" onclick="Canvas.deleteNode(${escJsAttr(n.id)})">🗑</button>
          </div>
          <div class="cv-node-head">
            <span class="cv-node-tag note">📝 创意便签</span>
            <span class="cv-node-meta">点击直接编辑</span>
          </div>
          <textarea class="cv-note-editor" placeholder="记录分镜脚本、角色设定或常用提示词…" oninput="Canvas.updateNoteText(${escJsAttr(n.id)}, this.value)">${esc(n.prompt || '')}</textarea>
          <div class="cv-node-resize" title="拖拽调整卡片宽度"></div>
        </div>`;
    }

    const isLoad = n.status === 'queued' || n.status === 'processing';
    const isErr = n.status === 'failed';
    const isVid = n.kind === 'video';
    const url = n.filename ? ('/v1/media/' + encodeURIComponent(n.filename)) : (n.url || '');
    const tagCls = n.isMerged ? 'merged' : (n.isUpload ? 'upload' : (isVid ? 'video' : 'image'));
    const tagTxt = n.isMerged
      ? `🎞 完整成片${n.clipCount ? ` (${n.clipCount}段)` : ''}`
      : (n.isUpload ? (isVid ? '📎 原视频' : '📎 参考图') : (isVid ? '🎬 视频' : '🎨 图片'));
    const anchorBadge = (!isVid && n.isAnchor) ? '<span class="cv-anchor-badge">📌 锁图锚点</span>' : '';
    const orderBadge = (Number(n.shotOrder) > 0)
      ? `<span class="cv-order-badge" onclick="event.stopPropagation();Canvas.editNodeLabel(${escJsAttr(n.id)})" title="点击修改合成序号或自定义名称">#${Number(n.shotOrder)}</span>`
      : '';
    const labelBarHtml = (n.label && String(n.label).trim())
      ? `<div class="cv-node-label-bar" onclick="event.stopPropagation();Canvas.editNodeLabel(${escJsAttr(n.id)})" title="点击修改节点自定义名称与合成序号"><span class="cv-node-label-txt">🏷 ${esc(n.label)}</span><span style="font-size:10.5px;opacity:.7">✎</span></div>`
      : '';
    const metaTxt = [n.aspectRatio, n.duration ? `${n.duration}s` : '', n.elapsed ? `${Number(n.elapsed).toFixed(0)}s` : ''].filter(Boolean).join(' · ');

    let floatBtns = '';
    if (!isLoad && !isErr && n.filename) {
      if (isVid) {
        floatBtns = `
          <button type="button" class="cv-nbtn" onclick="Canvas.editNodeLabel(${escJsAttr(n.id)})" title="自定义命名与设置合成顺序序号（#1/#2/#3…）">${Number(n.shotOrder) > 0 ? `🏷 #${Number(n.shotOrder)}` : '🏷 标号/命名'}</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.focusAction(${escJsAttr(n.id)}, 'video', 'extend_last_frame')">⏭ 续拍</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.openDirectorForContinue(${escJsAttr(n.id)})" title="抽尾帧交给 AI 导演撰写续拍词">🤖 导演续拍</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.breakdownVideoNode(${escJsAttr(n.id)})" title="一键离线抽取多张关键帧并交由 AI 导演拉片拆解全套分镜">📽 拉片</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.focusAction(${escJsAttr(n.id)}, 'video', 'video_edit')">✏️ 改视频</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.extractCurrentFrameNode(${escJsAttr(n.id)})" title="截取当前播放进度条定格帧为 PNG 到画布">📸 截帧</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.extractAndRepairLastFrame(${escJsAttr(n.id)})" title="抽取尾帧并自动填入高清修复去伪影指令，修完再续拍不崩脸">🧹 修尾帧</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.extractFrameNode(${escJsAttr(n.id)})" title="直接抽取最后一帧">🖼 尾帧</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.duplicateNode(${escJsAttr(n.id)})" title="复制节点做 A/B 变体对比">📋</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.previewNode(${escJsAttr(n.id)})" title="大屏高清播放">🔍</button>
          <a class="cv-nbtn" href="${esc(url)}" download="${esc(n.filename)}" style="text-decoration:none" title="下载视频">⬇</a>
          <button type="button" class="cv-nbtn danger" onclick="Canvas.deleteNode(${escJsAttr(n.id)})" title="移除节点">🗑</button>`;
      } else {
        floatBtns = `
          <button type="button" class="cv-nbtn" onclick="Canvas.editNodeLabel(${escJsAttr(n.id)})" title="给图片节点添加自定义命名或分镜序号">🏷 命名</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.toggleAnchorNode(${escJsAttr(n.id)})" title="设为全局视觉锚点（生成后续镜头时自动带图锁定角色长相/服装/画风）">${n.isAnchor ? '📌 已锁锚点' : '📌 设锚点'}</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.focusAction(${escJsAttr(n.id)}, 'image', 'edit')">✏️ 改图</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.focusAction(${escJsAttr(n.id)}, 'video', 'auto')">🎬 转视频</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.openDirectorForImageVision(${escJsAttr(n.id)})" title="交给 AI 导演看图反推提示词或视觉诊断">👁 导演反推</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.branchVariation(${escJsAttr(n.id)})">🔀 再抽</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.duplicateNode(${escJsAttr(n.id)})" title="复制节点做 A/B 变体对比">📋</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.previewNode(${escJsAttr(n.id)})" title="超清大图预览">🔍</button>
          <a class="cv-nbtn" href="${esc(url)}" download="${esc(n.filename)}" style="text-decoration:none" title="下载原图">⬇</a>
          <button type="button" class="cv-nbtn danger" onclick="Canvas.deleteNode(${escJsAttr(n.id)})" title="移除节点">🗑</button>`;
      }
    } else if (isErr) {
      floatBtns = `
        <button type="button" class="cv-nbtn" onclick="Canvas.retryNode(${escJsAttr(n.id)})">↻ 换号重试</button>
        <button type="button" class="cv-nbtn" onclick="Canvas.fillPromptFromNode(${escJsAttr(n.id)})">↩ 填词修改</button>
        <button type="button" class="cv-nbtn danger" onclick="Canvas.deleteNode(${escJsAttr(n.id)})">🗑 删除</button>`;
    } else {
      floatBtns = `
        <button type="button" class="cv-nbtn" onclick="Canvas.fillPromptFromNode(${escJsAttr(n.id)})">↩ 填词</button>
        <button type="button" class="cv-nbtn danger" onclick="Canvas.deleteNode(${escJsAttr(n.id)})">✕ 移除</button>`;
    }

    let mediaBody = '';
    if (isLoad) {
      const pct = Math.max(8, Math.min(99, Number(n.progress || 10)));
      mediaBody = `
        <div class="cv-ghost">
          <span class="cv-spin"></span>
          <div class="cv-ghost-status">${n.status === 'queued' ? '排队调度中…' : (isVid ? '正在生成视频…' : '正在绘制高清图片…')} (${pct}%)</div>
          <div class="cv-ghost-bar"><div class="cv-ghost-fill" style="width:${pct}%"></div></div>
        </div>`;
    } else if (isErr) {
      const hasAsk = Boolean(n.needsInput || (n.museChoices && n.museChoices.length) || /模型未生成媒体/.test(n.error || ''));
      if (hasAsk) {
        const replyTxt = n.museReply || n.error || '模型未生成媒体，需要进一步确认';
        const choices = Array.isArray(n.museChoices) ? n.museChoices : [];
        const choicesHtml = choices.length
          ? `<div class="cv-muse-choices">${choices.map(c =>
              `<button type="button" class="cv-muse-choice-btn" onclick="Canvas.replyNodeTask(${escJsAttr(n.id)}, ${escJsAttr(c)}, '')">👉 ${esc(c)}</button>`
            ).join('')}</div>`
          : '';
        const threadTag = n.museThreadUrl
          ? '<span class="cv-muse-ask-badge">原线程在线 · 可直接点击续接</span>'
          : '<span class="cv-muse-ask-badge" style="background:rgba(245,158,11,.15);color:#b45309">自动合并重发</span>';
        mediaBody = `
          <div class="cv-muse-ask" onpointerdown="event.stopPropagation()">
            <div class="cv-muse-ask-head">
              <span>💬 Muse 暂停等待确认</span>
              ${threadTag}
            </div>
            <div class="cv-muse-ask-body">${esc(replyTxt)}</div>
            ${choicesHtml}
            <div class="cv-muse-reply-row">
              <input type="text" class="cv-muse-reply-input" id="cvReplyIn_${esc(n.id)}" placeholder="或直接输入后续确认/修改指令…" onkeydown="if(event.key==='Enter'&&!event.isComposing&&event.keyCode!==229){event.preventDefault();Canvas.replyNodeTaskCustom(${escJsAttr(n.id)});}">
              <button type="button" class="btn-primary btn-xs" onclick="Canvas.replyNodeTaskCustom(${escJsAttr(n.id)})">发送</button>
            </div>
            <div class="cv-muse-ask-actions">
              <button type="button" class="btn-primary btn-xs" onclick="Canvas.replyNodeTask(${escJsAttr(n.id)}, '', '', true)" title="由大模型自动判断最佳选项并直接续接出片">🤖 AI 自动决策续接</button>
              <button type="button" class="btn-ghost btn-xs" onclick="Canvas.sendNodeToDirector(${escJsAttr(n.id)})" title="带入右侧 AI 导演工坊彻底消除冲突并重写提示词">🎬 导演重写</button>
              <button type="button" class="btn-ghost btn-xs" onclick="Canvas.retryNode(${escJsAttr(n.id)})">↻ 换号重试</button>
            </div>
          </div>`;
      } else {
        const hasParentVid = (n.parentIds || []).some(pid => {
          const pn = this.nodes.find(x => x.id === pid);
          return pn && pn.kind === 'video' && pn.filename && pn.status === 'completed';
        });
        mediaBody = `
          <div class="cv-err-box">
            <div>⚠️ ${esc(n.error || '生成失败')}</div>
            <div style="display:flex;gap:6px;flex-wrap:wrap;justify-content:center">
              ${hasParentVid ? `<button type="button" class="btn-primary btn-xs" onclick="Canvas.retryNodeAsExtend(${escJsAttr(n.id)})" title="自动抽取上一视频高清尾帧无缝续拍并自动拼接">⏭ 尾帧续拍重试</button>` : ''}
              <button type="button" class="${hasParentVid ? 'btn-ghost' : 'btn-primary'} btn-xs" onclick="Canvas.retryNode(${escJsAttr(n.id)})">↻ 换号重试</button>
              <button type="button" class="btn-ghost btn-xs" onclick="Canvas.sendNodeToDirector(${escJsAttr(n.id)})">🎬 AI 导演纠错</button>
            </div>
          </div>`;
      }
    } else if (isVid) {
      const posterAttr = n.filename ? ` poster="/v1/media/${encodeURIComponent(n.filename)}/thumbnail"` : '';
      mediaBody = `<video src="${esc(url)}"${posterAttr} controls muted loop playsinline preload="metadata"></video>`;
    } else {
      mediaBody = `<img src="${esc(url)}" alt="" decoding="async" ondblclick="Canvas.previewNode(${escJsAttr(n.id)})">`;
    }

    const promptText = n.prompt || n.filename || '参考素材';
    return `
      <div class="cv-node ${isSel ? 'is-selected' : ''} ${isLoad ? 'is-loading' : ''} ${isErr ? 'is-error' : ''} ${(!isVid && n.isAnchor) ? 'is-anchor' : ''}" data-nid="${esc(n.id)}">
        <div class="cv-node-float-bar">${floatBtns}</div>
        <div class="cv-port in" title="输入连接点"></div>
        <div class="cv-port out" title="按住向右拖线关联其他节点，或拖到空白处快速派生"></div>
        <div class="cv-node-head" ondblclick="event.stopPropagation();Canvas.editNodeLabel(${escJsAttr(n.id)})" title="双击可快速命名或设置合成序号">
          <span style="display:inline-flex;align-items:center;gap:4px">${orderBadge}<span class="cv-node-tag ${tagCls}">${tagTxt}</span>${anchorBadge}</span>
          <span class="cv-node-meta">${esc(metaTxt)}</span>
        </div>
        ${labelBarHtml}
        <div class="cv-node-media">${mediaBody}</div>
        <div class="cv-node-foot">
          <div class="cv-node-prompt ${n._expanded ? 'is-expanded' : ''}" onclick="Canvas.toggleNodePrompt(${escJsAttr(n.id)}, this)" title="点击展开/收起完整提示词">${esc(promptText)}</div>
          <div class="cv-node-foot-ops">
            <span>${n._expanded ? '点击收起' : '点击看全文'}</span>
            <span>
              <button type="button" class="cv-mini-link" onclick="Canvas.fillPromptFromNode(${escJsAttr(n.id)})" title="填入底部输入框继续修改">↩ 填词</button>
              <button type="button" class="cv-mini-link" onclick="Canvas.copyNodePrompt(${escJsAttr(n.id)})" title="复制提示词">📋 复制</button>
            </span>
          </div>
        </div>
        <div class="cv-node-resize" title="拖拽右下角自由调整卡片清晰展示尺寸"></div>
      </div>`;
  },

  toggleNodePrompt(nid, el) {
    const n = this.nodes.find(x => x.id === nid);
    if (!n) return;
    n._expanded = !n._expanded;
    if (el) el.classList.toggle('is-expanded', n._expanded);
    const hint = el?.parentElement?.querySelector('.cv-node-foot-ops > span:first-child');
    if (hint) hint.textContent = n._expanded ? '点击收起' : '点击看全文';
    this.renderEdges();
  },

  fillPromptFromNode(nid) {
    const n = this.nodes.find(x => x.id === nid);
    if (!n || !n.prompt) return;
    const inp = $('cvPromptInput');
    if (inp) {
      inp.value = n.prompt;
      inp.focus();
      this._syncPromptCounter();
      toast('✓ 已填入底部提示词编辑框', 'ok');
    }
  },

  copyNodePrompt(nid) {
    const n = this.nodes.find(x => x.id === nid);
    if (!n || !n.prompt) return;
    if (typeof Accounts !== 'undefined' && Accounts.copyText) {
      Accounts.copyText(n.prompt, '提示词已复制');
    } else if (navigator.clipboard) {
      navigator.clipboard.writeText(n.prompt).then(() => toast('✓ 提示词已复制', 'ok')).catch(() => {});
    }
  },

  updateNoteText(nid, val) {
    const n = this.nodes.find(x => x.id === nid);
    if (!n) return;
    if (!this._noteUndoTimer) this.pushHistory();
    clearTimeout(this._noteUndoTimer);
    this._noteUndoTimer = setTimeout(() => { this._noteUndoTimer = null; }, 1200);
    n.prompt = val;
    this.scheduleSave();
  },

  addNoteNode(worldX = null, worldY = null, initialText = '') {
    let textVal = initialText || '';
    if (typeof worldX === 'string') {
      textVal = worldX;
      worldX = null;
      worldY = null;
    }
    this.pushHistory();
    const pos = (worldX !== null && worldY !== null)
      ? { x: Math.round(worldX), y: Math.round(worldY) }
      : this._calcNextNodePos([]);
    const nId = `n_note_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
    this.nodes.push({
      id: nId,
      kind: 'note',
      status: 'completed',
      x: pos.x,
      y: pos.y,
      w: this.NOTE_W,
      prompt: textVal,
      parentIds: [],
    });
    this.selectedIds = new Set([nId]);
    this.renderAll();
    this.scheduleSave();
    setTimeout(() => {
      const ta = document.querySelector(`.cv-node[data-nid="${CSS.escape(nId)}"] textarea`);
      if (ta && !textVal) ta.focus();
    }, 30);
  },

  selectAll() {
    this.selectedIds = new Set(this.nodes.map(n => n.id));
    this.syncSelectionDom();
    this.renderComposerContext();
    this.renderMultiBar();
  },

  syncSelectionDom() {
    document.querySelectorAll('.cv-node').forEach(el => {
      el.classList.toggle('is-selected', this.selectedIds.has(el.dataset.nid));
    });
    this.renderEdges();
  },

  renderMultiBar() {
    const bar = $('cvMultiBar');
    if (!bar) return;
    if (this.selectedEdgeId) {
      const ed = this.edges.find(e => e.id === this.selectedEdgeId);
      if (ed) {
        bar.hidden = false;
        bar.innerHTML = `
          <span>已选连线：${esc(ed.label || '血缘关系')}</span>
          <button type="button" class="danger" onclick="Canvas.deleteSelectedEdge()">✂ 断开此连线 (Delete)</button>`;
        return;
      }
      this.selectedEdgeId = null;
    }
    const count = this.selectedIds.size;
    if (count < 2) {
      bar.hidden = true;
      return;
    }
    const selNodes = Array.from(this.selectedIds).map(id => this.nodes.find(n => n.id === id)).filter(Boolean);
    const vidCnt = selNodes.filter(n => n.kind === 'video' && n.status === 'completed' && n.filename).length;
    bar.hidden = false;
    bar.innerHTML = `
      <span>已选 ${count} 项</span>
      <button type="button" onclick="$('cvPromptInput')?.focus()">✨ 融合生成</button>
      ${vidCnt >= 2 ? `<button type="button" onclick="Canvas.autoNumberSelectedVideos()" title="按当前 Shift 点击选中的顺序，自动标号为 #1 ~ #${vidCnt}">🔢 按顺序标号 (#1~#${vidCnt})</button>` : ''}
      ${vidCnt >= 2 ? `<button type="button" onclick="Canvas.mergeVideos()">🎞 合并这 ${vidCnt} 段视频</button>` : ''}
      <button type="button" onclick="Canvas.alignSelectedRow()">▤ 水平对齐</button>
      <button type="button" class="danger" onclick="Canvas.deleteSelectedNodes()">🗑 批量删除</button>`;
  },

  selectEdge(eid) {
    this.selectedIds.clear();
    this.selectedEdgeId = (this.selectedEdgeId === eid) ? null : eid;
    this.syncSelectionDom();
    this.renderComposerContext();
    this.renderMultiBar();
  },

  deleteSelectedEdge() {
    if (!this.selectedEdgeId) return;
    this.pushHistory();
    this.edges = this.edges.filter(e => e.id !== this.selectedEdgeId);
    this.selectedEdgeId = null;
    this.renderEdges();
    this.renderMultiBar();
    this.scheduleSave();
    toast('✓ 已断开连线', 'ok');
  },

  alignSelectedRow() {
    const sel = Array.from(this.selectedIds).map(id => this.nodes.find(n => n.id === id)).filter(Boolean);
    if (sel.length < 2) return;
    this.pushHistory();
    sel.sort((a, b) => a.x - b.x || a.y - b.y);
    const baseY = sel[0].y;
    let curX = sel[0].x;
    sel.forEach(n => {
      n.x = curX;
      n.y = baseY;
      curX += (n.w || this.DEFAULT_W) + 48;
    });
    this.renderAll();
    this.scheduleSave();
    toast('✓ 已水平整齐对齐所选节点', 'ok');
  },

  renderEdges() {
    const svg = $('cvEdgesSvg');
    const vp = $('cvViewport');
    if (!svg || !vp) return;
    if (!svg._edgeDelegated) {
      svg._edgeDelegated = true;
      svg.addEventListener('pointerdown', (ev) => {
        const hit = ev.target && ev.target.closest ? ev.target.closest('.cv-edge-hit') : null;
        if (!hit) return;
        ev.stopPropagation();
        this.selectEdge(hit.dataset.eid);
      });
    }
    const vpRect = this._wire ? vp.getBoundingClientRect() : null;
    const elMap = new Map();
    document.querySelectorAll('.cv-node').forEach(el => elMap.set(el.dataset.nid, el));
    const nodeMap = new Map(this.nodes.map(n => [n.id, n]));
    const pieces = [];

    const getAnchor = (id, side) => {
      const n = nodeMap.get(id);
      const el = elMap.get(id);
      if (n) {
        const z = this.viewport.zoom;
        const sx = n.x * z + this.viewport.x;
        const sy = n.y * z + this.viewport.y;
        const sw = el ? (el.offsetWidth || Math.max(96, Math.round((n.w || this.DEFAULT_W) * z))) : Math.max(96, Math.round((n.w || this.DEFAULT_W) * z));
        const sh = el ? (el.offsetHeight || 260) : 260;
        return { x: side === 'out' ? (sx + sw) : sx, y: sy + sh / 2 };
      }
      if (el) {
        const rectVp = vpRect || vp.getBoundingClientRect();
        const r = el.getBoundingClientRect();
        const sx = r.left - rectVp.left;
        const sy = r.top - rectVp.top;
        return { x: side === 'out' ? (sx + r.width) : sx, y: sy + r.height / 2 };
      }
      return null;
    };

    const validKinds = new Set(['edit', 'i2v', 'extend', 'v2v', 'frame', 'merge', 'link']);
    this.edges.forEach(e => {
      const p1 = getAnchor(e.from, 'out');
      const p2 = getAnchor(e.to, 'in');
      if (!p1 || !p2) return;
      const dx = Math.max(54, Math.abs(p2.x - p1.x) * 0.42);
      const d = `M ${p1.x} ${p1.y} C ${p1.x + dx} ${p1.y}, ${p2.x - dx} ${p2.y}, ${p2.x} ${p2.y}`;
      const active = this.selectedIds.has(e.from) || this.selectedIds.has(e.to);
      const isEdgeSel = this.selectedEdgeId === e.id;
      const safeKind = validKinds.has(e.kind) ? e.kind : 'edit';
      const cls = `cv-edge-path kind-${safeKind}${active ? ' is-active' : ''}${isEdgeSel ? ' is-selected-edge' : ''}`;
      pieces.push(`<path class="cv-edge-hit" d="${d}" data-eid="${esc(e.id)}" />`);
      pieces.push(`<path class="${cls}" d="${d}" />`);
      if (e.label) {
        const mx = Math.round((p1.x + p2.x) / 2);
        const my = Math.round((p1.y + p2.y) / 2);
        const tw = Math.max(46, e.label.length * 12 + 14);
        pieces.push(`<rect class="cv-edge-label-bg" x="${mx - Math.round(tw / 2)}" y="${my - 10}" width="${tw}" height="20" rx="10" />`);
        pieces.push(`<text class="cv-edge-label-txt" x="${mx}" y="${my}">${esc(e.label)}</text>`);
      }
    });

    if (this._wire) {
      const p1 = getAnchor(this._wire.fromId, 'out');
      if (p1 && vpRect) {
        const x2 = Math.round(this._wire.curSX - vpRect.left);
        const y2 = Math.round(this._wire.curSY - vpRect.top);
        const dx = Math.max(50, Math.abs(x2 - p1.x) * 0.4);
        pieces.push(`<path class="cv-edge-path kind-edit is-active" style="stroke-dasharray:6 4" d="M ${p1.x} ${p1.y} C ${p1.x + dx} ${p1.y}, ${x2 - dx} ${y2}, ${x2} ${y2}" />`);
      }
    }
    svg.innerHTML = pieces.join('');
  },

  addEdge(from, to, kind = 'edit', label = '') {
    if (!from || !to || from === to) return;
    if (this.edges.some(e => e.from === from && e.to === to)) return;
    this.edges.push({ id: `e_${Date.now()}_${Math.random().toString(36).slice(2, 6)}`, from, to, kind, label });
  },

  /* ========== 右键上下文菜单 ========== */
  showContextMenu(clientX, clientY, nid) {
    const menu = $('cvCtxMenu');
    if (!menu) return;
    const items = [];
    if (nid) {
      const n = this.nodes.find(x => x.id === nid);
      if (!n) return;
      if (n.kind === 'image' && n.filename) {
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.editNodeLabel(${escJsAttr(nid)})"><span>🏷 自定义命名 / 标记序号</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.toggleAnchorNode(${escJsAttr(nid)})"><span>${n.isAnchor ? '📌 取消全局视觉锚点' : '📌 设为全局视觉锚点（锁脸/画风）'}</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.focusAction(${escJsAttr(nid)},'image','edit')"><span>✏️ 原地改图</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.focusAction(${escJsAttr(nid)},'video','auto')"><span>🎬 作首帧转视频</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.openDirectorForImageVision(${escJsAttr(nid)})"><span>👁 交由 AI 导演看图反推</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.branchVariation(${escJsAttr(nid)})"><span>🔀 分叉再抽一版</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.previewNode(${escJsAttr(nid)})"><span>🔍 超清大图预览</span></button>`);
      } else if (n.kind === 'video' && n.filename) {
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.editNodeLabel(${escJsAttr(nid)})"><span>🏷 自定义命名 / 设置合成序号 (#)</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.focusAction(${escJsAttr(nid)},'video','extend_last_frame')"><span>⏭ 尾帧续拍下一镜头</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.openDirectorForContinue(${escJsAttr(nid)})"><span>🤖 抽尾帧交 AI 导演续拍</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.breakdownVideoNode(${escJsAttr(nid)})"><span>📽 一键拉片拆镜（反推分镜）</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.extractAndRepairLastFrame(${escJsAttr(nid)})"><span>🧹 抽尾帧并进改图精修</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.focusAction(${escJsAttr(nid)},'video','video_edit')"><span>✏️ 修改此视频</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.extractCurrentFrameNode(${escJsAttr(nid)})"><span>📸 截取当前播放帧 PNG</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.extractFrameNode(${escJsAttr(nid)})"><span>🖼 离线抽取尾帧 PNG</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.previewNode(${escJsAttr(nid)})"><span>🔍 大屏高清播放</span></button>`);
      }
      if (n.prompt) {
        items.push(`<div class="cv-ctx-sep"></div>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.fillPromptFromNode(${escJsAttr(nid)})"><span>↩ 填入底部提示词框</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.copyNodePrompt(${escJsAttr(nid)})"><span>📋 复制完整提示词</span></button>`);
      }
      items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.resetNodeWidth(${escJsAttr(nid)})"><span>↔ 恢复默认卡片宽度</span></button>`);
      items.push(`<div class="cv-ctx-sep"></div>`);
      items.push(`<button type="button" class="cv-ctx-item danger" onclick="Canvas.hideContextMenu();Canvas.deleteNode(${escJsAttr(nid)})"><span>🗑 移除此节点</span></button>`);
    } else {
      const pt = this.screenToWorld(clientX, clientY);
      items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.addNoteNode(${Math.round(pt.x)},${Math.round(pt.y)})"><span>📝 在此处新建便签</span></button>`);
      items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();$('cvUploadInput')?.click()"><span>📤 上传本地图片/视频</span></button>`);
      items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.toggleMediaDrawer()"><span>🗂 打开媒体库抽屉</span></button>`);
      items.push(`<div class="cv-ctx-sep"></div>`);
      items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.autoLayout()"><span>✨ 按血缘自动整理排版</span></button>`);
      items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.fitView()"><span>⊡ 居中适配全部节点</span></button>`);
      items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.selectAll()"><span>☑ 全选所有节点</span></button>`);
    }
    menu.innerHTML = items.join('');
    menu.hidden = false;
    const mw = menu.offsetWidth || 184;
    const mh = menu.offsetHeight || 220;
    const left = Math.min(window.innerWidth - mw - 10, Math.max(10, clientX));
    const top = Math.min(window.innerHeight - mh - 74, Math.max(10, clientY));
    menu.style.left = `${Math.round(left)}px`;
    menu.style.top = `${Math.round(top)}px`;
  },

  hideContextMenu() {
    const menu = $('cvCtxMenu');
    if (menu) menu.hidden = true;
  },

  resetNodeWidth(nid) {
    const n = this.nodes.find(x => x.id === nid);
    if (!n) return;
    this.pushHistory();
    n.w = n.kind === 'note' ? this.NOTE_W : this.DEFAULT_W;
    this.applyViewport();
    this.scheduleSave();
  },

  /* ========== 底部魔法创作台联动 ========== */
  setKind(kind, silentSave = false) {
    this.kind = kind === 'video' ? 'video' : 'image';
    $$('#cvKindSeg button').forEach(b => b.classList.toggle('on', b.dataset.kind === this.kind));
    if ($('cvDurSel')) $('cvDurSel').hidden = this.kind !== 'video';
    if ($('cvConsistWrap')) $('cvConsistWrap').hidden = this.kind !== 'video';
    if ($('cvAutoConcatWrap')) $('cvAutoConcatWrap').hidden = this.kind !== 'video';
    if ($('cvConsistChk')) $('cvConsistChk').checked = Boolean(this.consistencyLock);
    if ($('cvAutoConcatChk')) $('cvAutoConcatChk').checked = Boolean(this.autoConcat);
    if (!silentSave) this._savePrefs();
    this.renderComposerContext();
  },

  setConsistencyLock(flag) {
    this.consistencyLock = Boolean(flag);
    if ($('cvConsistChk')) $('cvConsistChk').checked = this.consistencyLock;
    this._savePrefs();
  },

  setAutoConcat(flag) {
    this.autoConcat = Boolean(flag);
    localStorage.setItem(CV_AUTO_CONCAT_STORE, this.autoConcat ? '1' : '0');
    if ($('cvAutoConcatChk')) $('cvAutoConcatChk').checked = this.autoConcat;
    this.renderComposerContext();
    toast(this.autoConcat ? '🔗 已开启续拍后自动合成长视频' : '✓ 已关闭自动合成（续拍只保留独立片段，可随时用「🎞 合并成片」按序合成）', 'ok');
  },

  setBatchCount(n, silentSave = false) {
    this.batchCount = Math.max(1, Math.min(4, Number(n || 1)));
    const btn = $('cvRunBtn');
    if (btn) {
      btn.textContent = this.batchCount > 1 ? `并发 ×${this.batchCount} ↵` : '生成 ↵';
    }
    if (!silentSave) this._savePrefs();
  },

  setVidEditMode(mode) {
    this.vidEditMode = mode === 'extend_last_frame' ? 'extend_last_frame' : 'video_edit';
    this._savePrefs();
    this.renderComposerContext();
    this._lintPromptDraft();
    if (typeof PromptStudio !== 'undefined' && PromptStudio.syncCanvasContextBanner) {
      PromptStudio.syncCanvasContextBanner();
    }
  },

  getSelectedReadyNodes() {
    return Array.from(this.selectedIds)
      .map(id => this.nodes.find(n => n.id === id))
      .filter(n => n && n.kind !== 'note' && n.filename && n.status === 'completed');
  },

  getAnchorNodes() {
    return this.nodes.filter(n => n.kind === 'image' && n.status === 'completed' && n.filename && n.isAnchor);
  },

  toggleAnchorNode(nid) {
    const n = this.nodes.find(x => x.id === nid);
    if (!n || n.kind !== 'image' || !n.filename) return;
    this.pushHistory();
    n.isAnchor = !n.isAnchor;
    this.renderAll();
    this.scheduleSave();
    toast(n.isAnchor
      ? '📌 已锁定为全局角色/场景视觉锚点（后续生图、续拍与串行连拍可自动带图保持一致）'
      : '已取消该节点的视觉锚点锁定', 'ok');
  },

  renderAnchorBar() {
    const bar = $('cvAnchorBar');
    if (!bar) return;
    const anchors = this.getAnchorNodes();
    if (!anchors.length) {
      bar.hidden = true;
      bar.innerHTML = '';
      return;
    }
    bar.hidden = false;
    const chips = anchors.map(a => `
      <span class="cv-anchor-chip">
        <img src="/v1/media/${encodeURIComponent(a.filename)}" alt="">
        <span>${esc((a.prompt || a.filename).slice(0, 12))}</span>
        <button type="button" onclick="Canvas.toggleAnchorNode(${escJsAttr(a.id)})" title="取消锚点">×</button>
      </span>`).join('');
    bar.innerHTML = `
      <label style="display:inline-flex;align-items:center;gap:4px;font-weight:700;color:#b45309;cursor:pointer;white-space:nowrap">
        <input type="checkbox" ${this.autoAttachAnchors ? 'checked' : ''} onchange="Canvas.autoAttachAnchors=this.checked;Canvas._savePrefs();Canvas.renderComposerContext();">
        📌 视觉锁图锚点 (${anchors.length})
      </label>
      ${chips}`;
  },

  renderComposerContext() {
    this.renderAnchorBar();
    const row = $('cvCtxRow');
    const inp = $('cvPromptInput');
    if (!row) return;
    const sel = this.getSelectedReadyNodes();

    if (!sel.length) {
      row.hidden = true;
      row.innerHTML = '';
      if (inp) {
        inp.placeholder = this.kind === 'video'
          ? '输入画面与运镜描述，直接生成全新高清视频（Enter 发送，Shift+Enter 换行，顶部横条可向上拖拽拉伸）…'
          : '输入创意描述，直接生成全新高清图片（Enter 发送，Shift+Enter 换行，顶部横条可向上拖拽拉伸）…';
      }
      return;
    }

    row.hidden = false;
    let imgIdx = 0, vidIdx = 0;
    const canReorder = sel.length > 1;
    const pills = sel.map((n, idx) => {
      const url = '/v1/media/' + encodeURIComponent(n.filename);
      const orderBtns = canReorder
        ? `${idx > 0 ? `<button type="button" class="cv-ref-order-btn" onclick="Canvas.reorderSelectedRef(${idx}, -1)" title="前移顺序">‹</button>` : ''}${idx < sel.length - 1 ? `<button type="button" class="cv-ref-order-btn" onclick="Canvas.reorderSelectedRef(${idx}, 1)" title="后移顺序">›</button>` : ''}`
        : '';
      if (n.kind === 'video') {
        vidIdx += 1;
        return `<span class="cv-ref-pill video">🎬 [视频${vidIdx}] ${esc((n.prompt || n.filename).slice(0, 12))}${orderBtns}</span>`;
      }
      imgIdx += 1;
      return `<span class="cv-ref-pill"><img src="${esc(url)}" alt="">[图${imgIdx}] ${esc((n.prompt || n.filename).slice(0, 12))}${orderBtns}</span>`;
    }).join('');

    let modeSwitch = '';
    const allImgs = sel.length >= 2 && sel.every(x => x.kind === 'image');
    if (this.kind === 'video' && sel.length === 1 && sel[0].kind === 'video') {
      modeSwitch = `
        <div class="cv-mode-mini">
          <button type="button" class="${this.vidEditMode === 'extend_last_frame' ? 'on' : ''}" onclick="Canvas.setVidEditMode('extend_last_frame')">⏭ 尾帧续拍</button>
          <button type="button" class="${this.vidEditMode === 'video_edit' ? 'on' : ''}" onclick="Canvas.setVidEditMode('video_edit')">✏️ 原视频直改</button>
        </div>
        ${this.vidEditMode === 'extend_last_frame' ? `<label style="display:inline-flex;align-items:center;gap:4px;font-size:11.5px;cursor:pointer;white-space:nowrap"><input type="checkbox" ${this.autoConcat ? 'checked' : ''} onchange="Canvas.setAutoConcat(this.checked)">自动拼成长视频</label>` : ''}
        <button type="button" class="btn-ghost btn-xs" onclick="Canvas.openDirectorForContinue(${escJsAttr(sel[0].id)})" title="自动抽取该视频尾帧并交由 AI 导演看图撰写下一段无缝续拍提示词">🎬 导演写续拍词</button>`;
    } else if (this.kind === 'video' && allImgs) {
      modeSwitch = `
        <div class="cv-mode-mini">
          <button type="button" class="${this.img2vidMode !== 'start_end_frame' ? 'on' : ''}" onclick="Canvas.img2vidMode='auto';Canvas._savePrefs();Canvas.renderComposerContext()">🧩 多图融合</button>
          <button type="button" class="${this.img2vidMode === 'start_end_frame' ? 'on' : ''}" onclick="Canvas.img2vidMode='start_end_frame';Canvas._savePrefs();Canvas.renderComposerContext()" title="以 [图1] 为第 0 秒首帧、平滑过渡到 [图2] 为结尾定格帧，大幅抑制中段变形">🎯 首尾帧过渡</button>
        </div>`;
    }

    row.innerHTML = `
      <span style="color:var(--text-3);font-weight:600;white-space:nowrap">已引用：</span>
      ${pills}
      ${modeSwitch}
      <button type="button" class="btn-ghost btn-xs" style="margin-left:auto" onclick="Canvas.clearSelection()">× 取消引用</button>`;

    if (inp) {
      if (sel.length > 1) {
        inp.placeholder = '输入多素材融合指令（可用 [图1]、[视频1] 指代上方素材）…';
      } else if (this.kind === 'video' && sel[0].kind === 'video') {
        inp.placeholder = this.vidEditMode === 'extend_last_frame'
          ? '描述接下来的续拍动作与镜头推进（将自动抽取尾帧无缝延续）…'
          : '描述对这段视频的修改（如：保持人物不变，把背景换成雨夜霓虹）…';
      } else if (this.kind === 'video') {
        inp.placeholder = '描述这张首帧图如何动起来（运镜、动作、光影变化）…';
      } else if (sel[0].kind === 'video') {
        inp.placeholder = '基于选中视频参考画面生成新图片（重绘定帧、换画风、延展角色）…';
      } else {
        inp.placeholder = '输入对选中图片的修改要求（换背景、改风格、调整局部细节）…';
      }
    }
    this._lintPromptDraft();
    if (typeof PromptStudio !== 'undefined' && PromptStudio.syncCanvasContextBanner) {
      PromptStudio.syncCanvasContextBanner();
    }
  },

  clearSelection() {
    this.selectedIds.clear();
    this.selectedEdgeId = null;
    this.syncSelectionDom();
    this.renderComposerContext();
    this.renderMultiBar();
  },

  reorderSelectedRef(idx, delta) {
    const arr = Array.from(this.selectedIds);
    const ready = this.getSelectedReadyNodes().map(n => n.id);
    const idA = ready[idx];
    const idB = ready[idx + delta];
    if (!idA || !idB) return;
    const posA = arr.indexOf(idA);
    const posB = arr.indexOf(idB);
    if (posA < 0 || posB < 0) return;
    [arr[posA], arr[posB]] = [arr[posB], arr[posA]];
    this.selectedIds = new Set(arr);
    this.renderComposerContext();
  },

  toggleStyleRow() {
    const row = $('cvStyleRow');
    if (row) row.hidden = !row.hidden;
  },

  appendStylePreset(text) {
    const inp = $('cvPromptInput');
    if (!inp) return;
    const cur = inp.value.trim();
    inp.value = cur ? `${cur}，${text}` : text;
    inp.focus();
    this._syncPromptCounter();
    toast('✓ 已追加风格描述', 'ok');
  },

  toggleMiniMap() {
    this.showMiniMap = !this.showMiniMap;
    this._savePrefs();
    this.renderMiniMap();
  },

  renderMiniMap() {
    const box = $('cvMiniMap');
    if (!box) return;
    if (!this.showMiniMap || !this.nodes.length) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    this.nodes.forEach(n => {
      const nw = n.w || this.DEFAULT_W;
      minX = Math.min(minX, n.x);
      minY = Math.min(minY, n.y);
      maxX = Math.max(maxX, n.x + nw);
      maxY = Math.max(maxY, n.y + 280);
    });
    const pad = 160;
    minX -= pad; minY -= pad; maxX += pad; maxY += pad;
    const bw = Math.max(600, maxX - minX);
    const bh = Math.max(400, maxY - minY);
    const mw = 176, mh = 116;
    const s = Math.min(mw / bw, mh / bh);
    const ox = (mw - bw * s) / 2;
    const oy = (mh - bh * s) / 2;
    const rects = this.nodes.map(n => {
      const x = ox + (n.x - minX) * s;
      const y = oy + (n.y - minY) * s;
      const w = Math.max(6, (n.w || this.DEFAULT_W) * s);
      const h = Math.max(5, 220 * s);
      const fill = this.selectedIds.has(n.id) ? '#2563eb' : (n.kind === 'video' ? '#8b5cf6' : (n.kind === 'note' ? '#f59e0b' : '#64748b'));
      return `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${w.toFixed(1)}" height="${h.toFixed(1)}" rx="2" fill="${fill}" opacity="0.85" />`;
    }).join('');
    const vp = $('cvViewport');
    const vr = vp ? vp.getBoundingClientRect() : { width: 1200, height: 800 };
    const vx = ox + ((-this.viewport.x / this.viewport.zoom) - minX) * s;
    const vy = oy + ((-this.viewport.y / this.viewport.zoom) - minY) * s;
    const vw = (vr.width / this.viewport.zoom) * s;
    const vh = (vr.height / this.viewport.zoom) * s;
    box.innerHTML = `<svg viewBox="0 0 ${mw} ${mh}">${rects}<rect x="${vx.toFixed(1)}" y="${vy.toFixed(1)}" width="${Math.max(10, vw).toFixed(1)}" height="${Math.max(8, vh).toFixed(1)}" fill="rgba(37,99,235,0.12)" stroke="#2563eb" stroke-width="1.2" rx="2" /></svg>`;
    box.onclick = (e) => {
      const r = box.getBoundingClientRect();
      const wx = minX + (e.clientX - r.left - ox) / s;
      const wy = minY + (e.clientY - r.top - oy) / s;
      this.viewport.x = Math.round(vr.width / 2 - wx * this.viewport.zoom);
      this.viewport.y = Math.round(vr.height / 2 - wy * this.viewport.zoom);
      this.applyViewport();
      this.scheduleSave();
    };
  },

  exportStoryboard() {
    if (!this.nodes.length) return toast('当前画布暂无节点可导出', 'warn');
    const sorted = [...this.nodes].sort((a, b) => a.x - b.x || a.y - b.y);
    const cards = sorted.map((n, idx) => {
      const url = n.filename ? (location.origin + '/v1/media/' + encodeURIComponent(n.filename)) : '';
      const mediaHtml = n.kind === 'note'
        ? `<div class="note">${esc(n.prompt || '')}</div>`
        : (n.kind === 'video' && url
          ? `<video src="${esc(url)}" controls muted playsinline></video>`
          : (url ? `<img src="${esc(url)}" alt="">` : `<div class="note">未生成完成</div>`));
      return `<article class="shot"><div class="head"><span>#${idx + 1} · ${n.kind === 'video' ? '🎬 视频' : (n.kind === 'note' ? '📝 便签' : '🎨 图片')}</span><span>${esc([n.aspectRatio, n.duration ? n.duration + 's' : ''].filter(Boolean).join(' · '))}</span></div>${mediaHtml}<p>${esc(n.prompt || n.filename || '')}</p></article>`;
    }).join('\n');
    const html = `<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>${esc(this.title)} · Muse 故事板</title><style>body{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;background:#f8fafc;color:#0f172a;margin:0;padding:28px}h1{margin:0 0 6px;font-size:22px}.sub{color:#64748b;font-size:13px;margin-bottom:22px}.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:16px}.shot{background:#fff;border:1px solid #e2e8f0;border-radius:14px;overflow:hidden;padding:12px}.head{display:flex;justify-content:space-between;font-size:12px;font-weight:700;color:#475569;margin-bottom:8px}img,video{width:100%;max-height:340px;object-fit:contain;border-radius:10px;background:#0f172a}p,.note{font-size:12.5px;line-height:1.6;color:#334155;white-space:pre-wrap;word-break:break-word;margin:10px 0 0}</style></head><body><h1>🎨 ${esc(this.title)}</h1><div class="sub">由 Muse Hub 无限创意画布导出 · 共 ${sorted.length} 个分镜节点 · ${new Date().toLocaleString()}</div><div class="grid">${cards}</div></body></html>`;
    const blob = new Blob([html], { type: 'text/html;charset=utf-8' });
    downloadBlob(blob, `muse-storyboard-${new Date().toISOString().slice(0, 10)}.html`);
    toast('✓ 已导出分镜故事板 HTML（浏览器打开可打印或另存 PDF）', 'ok');
  },

  focusAction(nid, targetKind, mode) {
    this.selectedIds = new Set([nid]);
    this.kind = targetKind === 'video' ? 'video' : 'image';
    if (targetKind === 'video' && (mode === 'video_edit' || mode === 'extend_last_frame')) {
      this.vidEditMode = mode;
    }
    this.setKind(this.kind);
    this.syncSelectionDom();
    this.renderMultiBar();
    $('cvPromptInput')?.focus();
  }
};
