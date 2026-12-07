/* ============================================
   Muse Canvas Studio v2 — Retina 矢量高清无限画布引擎
   零模糊屏幕空间投影 · 可拉伸提示词台 · 节点自由缩放 · 并发抽卡 · 便签 · 右键菜单 · 粘贴入图 · 撤销重做
   ============================================ */

const CV_PROMPT_H_STORE = 'muse_cv_prompt_h';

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
  showMiniMap: false,
  _readyAccounts: [],

  // 撤销 / 重做历史栈
  _undoStack: [],
  _redoStack: [],

  // 底部魔法创作台状态
  kind: 'image',             // 'image' | 'video'
  vidEditMode: 'extend_last_frame', // 默认优先最稳的尾帧无缝续拍，支持随时切换 'video_edit'
  autoConcat: true,
  batchCount: 1,             // 1 | 2 | 4
  enhancing: false,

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

    // 恢复上次拉伸后的提示词输入框高度
    const savedH = Number(localStorage.getItem(CV_PROMPT_H_STORE) || 0);
    const pInp = $('cvPromptInput');
    if (pInp && savedH >= 36 && savedH <= 380) {
      pInp.style.height = `${Math.round(savedH)}px`;
      this._syncExpandBtn(savedH);
    }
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

    // 滚轮以鼠标为中心缩放（100% Retina 物理像素投影，绝不糊）
    vp.addEventListener('wheel', (e) => {
      e.preventDefault();
      this.hideContextMenu();
      const rect = vp.getBoundingClientRect();
      const mx = e.clientX - rect.left;
      const my = e.clientY - rect.top;
      const factor = e.deltaY < 0 ? 1.09 : 0.92;
      this.zoomAt(this.viewport.zoom * factor, mx, my);
    }, { passive: false });

    // 画布空白处平移 或 Shift 框选
    vp.addEventListener('pointerdown', (e) => {
      this.hideContextMenu();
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
        vp.setPointerCapture(e.pointerId);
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
        vp.setPointerCapture(e.pointerId);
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
        if (toId && toId !== fromId) {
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

  undo() {
    if (!this._undoStack.length) return;
    this._redoStack.push(this._snapshot());
    const prev = JSON.parse(this._undoStack.pop());
    this.nodes = prev.nodes || [];
    this.edges = prev.edges || [];
    this.selectedIds.clear();
    this.renderAll();
    this.scheduleSave();
    this._syncHistoryBtns();
    toast('已撤销上一步操作');
  },

  redo() {
    if (!this._redoStack.length) return;
    this._undoStack.push(this._snapshot());
    const next = JSON.parse(this._redoStack.pop());
    this.nodes = next.nodes || [];
    this.edges = next.edges || [];
    this.selectedIds.clear();
    this.renderAll();
    this.scheduleSave();
    this._syncHistoryBtns();
    toast('已重做操作');
  },

  _syncHistoryBtns() {
    if ($('cvUndoBtn')) $('cvUndoBtn').disabled = !this._undoStack.length;
    if ($('cvRedoBtn')) $('cvRedoBtn').disabled = !this._redoStack.length;
  },

  /* ========== 提示词面板拉伸 & 计数 ========== */
  _syncPromptCounter() {
    const inp = $('cvPromptInput');
    const cnt = $('cvPromptCount');
    const clr = $('cvPromptClear');
    const len = inp ? inp.value.length : 0;
    if (cnt) cnt.textContent = len ? `${len} 字` : '';
    if (clr) clr.hidden = len === 0;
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
        const targetId = (this.boardId && this.canvases.some(c => c.id === this.boardId))
          ? this.boardId
          : this.canvases[0].id;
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
      const cur = sel.value || '';
      sel.innerHTML = `<option value="">⚡ 自动 (${list.length}号)</option>` + list.map(a => {
        const tag = a.remark ? `${a.remark}` : (a.label || a.id);
        return `<option value="${esc(a.id)}" ${a.id === cur ? 'selected' : ''}>${esc(tag.slice(0, 14))}</option>`;
      }).join('');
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
    // 切换画布前先冲刷未落盘的防抖改动，防止丢数据或跨板覆写
    if (this._saveTimer) {
      clearTimeout(this._saveTimer);
      this._saveTimer = null;
      if (this.boardId && this.boardId !== cid) {
        await this.saveNow();
      }
    }
    this.stopAllPolls();
    const board = await api(`/admin/canvases/${encodeURIComponent(cid)}`);
    this.boardId = board.id;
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
      await api(`/admin/canvases/${encodeURIComponent(this.boardId)}`, { method: 'DELETE' });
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
    const sx = Math.round(node.x * z + this.viewport.x);
    const sy = Math.round(node.y * z + this.viewport.y);
    const sw = Math.max(150, Math.round(wBase * z));
    el.style.left = `${sx}px`;
    el.style.top = `${sy}px`;
    el.style.width = `${sw}px`;
    el.classList.toggle('is-compact', z < 0.65);
  },

  _scheduleViewportFrame() {
    if (this._rafPending) return;
    this._rafPending = true;
    requestAnimationFrame(() => {
      this._rafPending = false;
      this.applyViewport();
    });
  },

  applyViewport() {
    const page = $('page-canvas');
    const z = this.viewport.zoom;
    if (page) {
      const step = Math.max(14, Math.round(24 * z));
      page.style.backgroundSize = `${step}px ${step}px`;
      page.style.backgroundPosition = `${Math.round(this.viewport.x)}px ${Math.round(this.viewport.y)}px`;
    }
    if ($('cvZoomTxt')) $('cvZoomTxt').textContent = `${Math.round(z * 100)}%`;

    const nodeMap = new Map(this.nodes.map(n => [n.id, n]));
    document.querySelectorAll('.cv-node').forEach(el => {
      const n = nodeMap.get(el.dataset.nid);
      if (n) this.applyNodeGeometry(el, n);
    });
    this.renderEdges();
    this.renderMiniMap();
  },

  zoomAt(nextZoom, mx, my) {
    const clamped = Math.max(0.35, Math.min(2.0, nextZoom));
    const ratio = clamped / this.viewport.zoom;
    this.viewport.x = Math.round(mx - (mx - this.viewport.x) * ratio);
    this.viewport.y = Math.round(my - (my - this.viewport.y) * ratio);
    this.viewport.zoom = clamped;
    this._scheduleViewportFrame();
    this.scheduleSave();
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
      const nw = n.w || (n.kind === 'note' ? this.NOTE_W : this.DEFAULT_W);
      minX = Math.min(minX, n.x);
      minY = Math.min(minY, n.y);
      maxX = Math.max(maxX, n.x + nw);
      maxY = Math.max(maxY, n.y + 320);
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
    const tagTxt = n.isMerged ? '🎞 完整成片' : (n.isUpload ? (isVid ? '📎 原视频' : '📎 参考图') : (isVid ? '🎬 视频' : '🎨 图片'));
    const metaTxt = [n.aspectRatio, n.duration ? `${n.duration}s` : '', n.elapsed ? `${Number(n.elapsed).toFixed(0)}s` : ''].filter(Boolean).join(' · ');

    let floatBtns = '';
    if (!isLoad && !isErr && n.filename) {
      if (isVid) {
        floatBtns = `
          <button type="button" class="cv-nbtn" onclick="Canvas.focusAction(${escJsAttr(n.id)}, 'video', 'extend_last_frame')">⏭ 续拍</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.openDirectorForContinue(${escJsAttr(n.id)})" title="抽尾帧交给 AI 导演撰写续拍词">🤖 导演续拍</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.focusAction(${escJsAttr(n.id)}, 'video', 'video_edit')">✏️ 改视频</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.extractCurrentFrameNode(${escJsAttr(n.id)})" title="截取当前播放进度条定格帧为 PNG 到画布">📸 截帧</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.extractFrameNode(${escJsAttr(n.id)})" title="直接抽取最后一帧">🖼 尾帧</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.previewNode(${escJsAttr(n.id)})" title="大屏高清播放">🔍</button>
          <a class="cv-nbtn" href="${esc(url)}" download="${esc(n.filename)}" style="text-decoration:none" title="下载视频">⬇</a>
          <button type="button" class="cv-nbtn danger" onclick="Canvas.deleteNode(${escJsAttr(n.id)})" title="移除节点">🗑</button>`;
      } else {
        floatBtns = `
          <button type="button" class="cv-nbtn" onclick="Canvas.focusAction(${escJsAttr(n.id)}, 'image', 'edit')">✏️ 改图</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.focusAction(${escJsAttr(n.id)}, 'video', 'auto')">🎬 转视频</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.openDirectorForImageVision(${escJsAttr(n.id)})" title="交给 AI 导演看图反推提示词或视觉诊断">👁 导演反推</button>
          <button type="button" class="cv-nbtn" onclick="Canvas.branchVariation(${escJsAttr(n.id)})">🔀 再抽</button>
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
              <input type="text" class="cv-muse-reply-input" id="cvReplyIn_${esc(n.id)}" placeholder="或直接输入后续确认/修改指令…" onkeydown="if(event.key==='Enter'){event.preventDefault();Canvas.replyNodeTaskCustom(${escJsAttr(n.id)});}">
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
      <div class="cv-node ${isSel ? 'is-selected' : ''} ${isLoad ? 'is-loading' : ''} ${isErr ? 'is-error' : ''}" data-nid="${esc(n.id)}">
        <div class="cv-node-float-bar">${floatBtns}</div>
        <div class="cv-port in" title="输入连接点"></div>
        <div class="cv-port out" title="按住向右拖线关联其他节点，或拖到空白处快速派生"></div>
        <div class="cv-node-head">
          <span class="cv-node-tag ${tagCls}">${tagTxt}</span>
          <span class="cv-node-meta">${esc(metaTxt)}</span>
        </div>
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
    const vpRect = vp.getBoundingClientRect();
    const elMap = new Map();
    document.querySelectorAll('.cv-node').forEach(el => elMap.set(el.dataset.nid, el));
    const nodeMap = new Map(this.nodes.map(n => [n.id, n]));
    const pieces = [];

    const getAnchor = (id, side) => {
      const el = elMap.get(id);
      if (el) {
        const x = side === 'out' ? (el.offsetLeft + el.offsetWidth) : el.offsetLeft;
        const y = el.offsetTop + Math.round(el.offsetHeight / 2);
        return { x, y };
      }
      const n = nodeMap.get(id);
      if (!n) return null;
      const z = this.viewport.zoom;
      const sw = Math.round((n.w || this.DEFAULT_W) * z);
      const sx = Math.round(n.x * z + this.viewport.x);
      const sy = Math.round(n.y * z + this.viewport.y);
      return { x: side === 'out' ? sx + sw : sx, y: sy + 130 };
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
      if (p1) {
        const x2 = Math.round(this._wire.curSX - vpRect.left);
        const y2 = Math.round(this._wire.curSY - vpRect.top);
        const dx = Math.max(50, Math.abs(x2 - p1.x) * 0.4);
        pieces.push(`<path class="cv-edge-path kind-edit is-active" style="stroke-dasharray:6 4" d="M ${p1.x} ${p1.y} C ${p1.x + dx} ${p1.y}, ${x2 - dx} ${y2}, ${x2} ${y2}" />`);
      }
    }
    svg.innerHTML = pieces.join('');
    svg.querySelectorAll('.cv-edge-hit').forEach(hit => {
      hit.addEventListener('pointerdown', (ev) => {
        ev.stopPropagation();
        this.selectEdge(hit.dataset.eid);
      });
    });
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
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.focusAction(${escJsAttr(nid)},'image','edit')"><span>✏️ 原地改图</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.focusAction(${escJsAttr(nid)},'video','auto')"><span>🎬 作首帧转视频</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.branchVariation(${escJsAttr(nid)})"><span>🔀 分叉再抽一版</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.previewNode(${escJsAttr(nid)})"><span>🔍 超清大图预览</span></button>`);
      } else if (n.kind === 'video' && n.filename) {
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.focusAction(${escJsAttr(nid)},'video','video_edit')"><span>✏️ 修改此视频</span></button>`);
        items.push(`<button type="button" class="cv-ctx-item" onclick="Canvas.hideContextMenu();Canvas.focusAction(${escJsAttr(nid)},'video','extend_last_frame')"><span>⏭ 尾帧续拍下一镜头</span></button>`);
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
  setKind(kind) {
    this.kind = kind === 'video' ? 'video' : 'image';
    $$('#cvKindSeg button').forEach(b => b.classList.toggle('on', b.dataset.kind === this.kind));
    if ($('cvDurSel')) $('cvDurSel').hidden = this.kind !== 'video';
    this.renderComposerContext();
  },

  setBatchCount(n) {
    this.batchCount = Math.max(1, Math.min(4, Number(n || 1)));
    const btn = $('cvRunBtn');
    if (btn) {
      btn.textContent = this.batchCount > 1 ? `并发 ×${this.batchCount} ↵` : '生成 ↵';
    }
  },

  setVidEditMode(mode) {
    this.vidEditMode = mode === 'extend_last_frame' ? 'extend_last_frame' : 'video_edit';
    this.renderComposerContext();
    if (typeof PromptStudio !== 'undefined' && PromptStudio.syncCanvasContextBanner) {
      PromptStudio.syncCanvasContextBanner();
    }
  },

  getSelectedReadyNodes() {
    return Array.from(this.selectedIds)
      .map(id => this.nodes.find(n => n.id === id))
      .filter(n => n && n.kind !== 'note' && n.filename && n.status === 'completed');
  },

  renderComposerContext() {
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
    if (this.kind === 'video' && sel.length === 1 && sel[0].kind === 'video') {
      modeSwitch = `
        <div class="cv-mode-mini">
          <button type="button" class="${this.vidEditMode === 'extend_last_frame' ? 'on' : ''}" onclick="Canvas.setVidEditMode('extend_last_frame')">⏭ 尾帧续拍</button>
          <button type="button" class="${this.vidEditMode === 'video_edit' ? 'on' : ''}" onclick="Canvas.setVidEditMode('video_edit')">✏️ 原视频直改</button>
        </div>
        ${this.vidEditMode === 'extend_last_frame' ? `<label style="display:inline-flex;align-items:center;gap:4px;font-size:11.5px;cursor:pointer;white-space:nowrap"><input type="checkbox" ${this.autoConcat ? 'checked' : ''} onchange="Canvas.autoConcat=this.checked">自动拼成长视频</label>` : ''}
        <button type="button" class="btn-ghost btn-xs" onclick="Canvas.openDirectorForContinue(${escJsAttr(sel[0].id)})" title="自动抽取该视频尾帧并交由 AI 导演看图撰写下一段无缝续拍提示词">🎬 导演写续拍词</button>`;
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
  },

  /* ========== 核心生成（支持 1× / 2× / 4× 并发抽卡 + 幽灵节点） ========== */
  _calcNextNodePos(parents) {
    if (parents && parents.length) {
      const maxX = Math.max(...parents.map(p => p.x + (p.w || this.DEFAULT_W)));
      const avgY = parents.reduce((s, p) => s + p.y, 0) / parents.length;
      const baseX = Math.round(maxX + 96);
      let candY = Math.round(avgY);
      while (this.nodes.some(n => Math.abs(n.x - baseX) < 260 && Math.abs(n.y - candY) < 240)) {
        candY += 320;
      }
      return { x: baseX, y: candY };
    }
    const vp = $('cvViewport');
    const rect = vp ? vp.getBoundingClientRect() : { width: 1200, height: 760 };
    const center = this.screenToWorld(rect.left + rect.width / 2, rect.top + rect.height * 0.38);
    let x = Math.round(center.x - this.DEFAULT_W / 2);
    let y = Math.round(center.y - 140);
    while (this.nodes.some(n => Math.abs(n.x - x) < 260 && Math.abs(n.y - y) < 220)) {
      x += this.DEFAULT_W + 48;
    }
    return { x, y };
  },

  async generate(overrideOpts = null) {
    const inp = $('cvPromptInput');
    const prompt = ((overrideOpts && overrideOpts.prompt) || (inp && inp.value) || '').trim();
    if (!prompt) return toast('请先在底部输入框填写创意或修改指令', 'warn');

    const kind = (overrideOpts && overrideOpts.kind) || this.kind;
    const parents = (overrideOpts && overrideOpts.parents) || this.getSelectedReadyNodes();
    const ratio = (overrideOpts && overrideOpts.aspectRatio) ?? ($('cvRatioSel')?.value || '');
    const dur = (overrideOpts && overrideOpts.duration) ?? (kind === 'video' ? Number($('cvDurSel')?.value || 5) : 0);
    const editMode = (overrideOpts && overrideOpts.editMode) || (
      kind === 'video' && parents.length === 1 && parents[0].kind === 'video' ? this.vidEditMode : 'auto'
    );
    const autoConcat = (overrideOpts && overrideOpts.autoConcat !== undefined) ? overrideOpts.autoConcat : this.autoConcat;
    const count = (overrideOpts && overrideOpts.count) || (overrideOpts ? 1 : this.batchCount);

    if (!overrideOpts && inp) {
      inp.value = '';
      this._syncPromptCounter();
    }

    this.pushHistory();
    const createdNodes = [];
    for (let i = 0; i < count; i++) {
      const pos = this._calcNextNodePos(parents);
      const nodeId = `n_${Date.now()}_${i}_${Math.random().toString(36).slice(2, 6)}`;
      const node = {
        id: nodeId,
        kind,
        status: 'queued',
        progress: 8,
        x: pos.x,
        y: pos.y,
        w: this.DEFAULT_W,
        prompt,
        aspectRatio: ratio,
        duration: dur || null,
        editMode,
        autoConcat: Boolean(autoConcat),
        parentIds: parents.map(p => p.id),
        taskId: '',
        threadId: (parents[0] && parents[0].threadId) || '',
        filename: '',
        url: '',
        error: '',
      };
      this.nodes.push(node);
      createdNodes.push(node);

      parents.forEach(p => {
        let eKind = 'edit';
        let eLabel = '改图';
        if (parents.length > 1) { eKind = 'edit'; eLabel = '多素材融合'; }
        else if (kind === 'video' && p.kind === 'image') { eKind = 'i2v'; eLabel = '转视频'; }
        else if (kind === 'video' && p.kind === 'video') {
          eKind = editMode === 'extend_last_frame' ? 'extend' : 'v2v';
          eLabel = editMode === 'extend_last_frame' ? '尾帧续拍' : '改视频';
        }
        this.addEdge(p.id, nodeId, eKind, eLabel);
      });
    }

    this.selectedIds = new Set(createdNodes.map(n => n.id));
    this.renderAll();
    this.scheduleSave();

    // 并发派发任务，后端多号防封池自动错峰/分号调度
    await Promise.all(createdNodes.map(node => this._submitNodeTask(node, parents)));
  },

  async _submitNodeTask(node, parents) {
    const originBoardId = this.boardId;
    const targetNodeId = node.id;
    const selectedAccountId = ($('cvAccSel')?.value || '').trim();
    const getLiveNode = () => (this.boardId === originBoardId ? this.nodes.find(x => x.id === targetNodeId) : null);
    try {
      const images = [];
      const videos = [];
      parents.forEach(p => {
        if (!p.filename) return;
        const ref = `media://${p.filename}`;
        if (p.kind === 'video') videos.push(ref);
        else images.push(ref);
      });

      if (node.kind === 'video') {
        const payload = {
          prompt: node.prompt,
          model: 'muse-video',
          edit_mode: node.editMode || 'auto',
          auto_concat: Boolean(node.autoConcat),
        };
        if (node.aspectRatio) payload.aspect_ratio = node.aspectRatio;
        if (node.duration) payload.duration = node.duration;
        if (node.threadId) payload.thread_id = node.threadId;
        if (selectedAccountId) payload.account_id = selectedAccountId;

        if (parents.length === 1 && parents[0].kind === 'video') {
          if (parents[0].taskId) payload.parent_task_id = parents[0].taskId;
          if (parents[0].filename) payload.parent_media = parents[0].filename;
        } else {
          if (images.length) payload.images = images;
          if (videos.length) payload.videos = videos;
          if (parents.length === 1 && parents[0].taskId) payload.parent_task_id = parents[0].taskId;
        }
        const task = await api('/v1/videos', { method: 'POST', body: JSON.stringify(payload) });
        const live = getLiveNode();
        if (!live) return;
        live.taskId = task.task_id || task.id;
        if (task.thread_id) live.threadId = task.thread_id;
        this.startPollNode(live.id, 'video', live.taskId, originBoardId);
      } else {
        const payload = { prompt: node.prompt, model: 'muse-image', async: true };
        if (node.aspectRatio) payload.aspect_ratio = node.aspectRatio;
        if (node.threadId) payload.thread_id = node.threadId;
        if (selectedAccountId) payload.account_id = selectedAccountId;
        if (images.length) payload.images = images;
        if (videos.length) payload.videos = videos;
        if (parents.length === 1) {
          if (parents[0].taskId) payload.parent_task_id = parents[0].taskId;
          else if (parents[0].filename) payload.parent_media = parents[0].filename;
        }
        const endpoint = (images.length || videos.length || parents.length) ? '/v1/images/edits' : '/v1/images/tasks';
        const task = await api(endpoint, { method: 'POST', body: JSON.stringify(payload) });
        const live = getLiveNode();
        if (!live) return;
        live.taskId = task.task_id || task.id;
        if (task.thread_id) live.threadId = task.thread_id;
        this.startPollNode(live.id, 'image', live.taskId, originBoardId);
      }
      this.updateQueueBadge();
      this.scheduleSave();
    } catch (e) {
      const live = getLiveNode();
      if (!live) return;
      live.status = 'failed';
      live.error = e.message || '提交任务失败';
      this.renderAll();
      this.scheduleSave();
      toast('提交失败：' + live.error, 'bad');
    }
  },

  startPollNode(nodeId, kind, taskId, originBoardId = null) {
    const boardAtStart = originBoardId || this.boardId;
    if (this._pollTimers.has(nodeId)) {
      clearTimeout(this._pollTimers.get(nodeId));
      this._pollTimers.delete(nodeId);
    }
    const token = (this._pollTokens.get(nodeId) || 0) + 1;
    this._pollTokens.set(nodeId, token);
    const pollUrl = kind === 'video' ? `/v1/videos/${encodeURIComponent(taskId)}` : `/v1/images/tasks/${encodeURIComponent(taskId)}`;

    const tick = async () => {
      if (this._pollTokens.get(nodeId) !== token || this.boardId !== boardAtStart || State.page !== 'canvas') {
        this._pollTimers.delete(nodeId);
        return;
      }
      const node = this.nodes.find(x => x.id === nodeId);
      if (!node || node.status === 'completed' || node.status === 'failed') {
        this._pollTimers.delete(nodeId);
        return;
      }
      try {
        const st = await api(pollUrl);
        if (this._pollTokens.get(nodeId) !== token || this.boardId !== boardAtStart) return;
        const live = this.nodes.find(x => x.id === nodeId);
        if (!live) return;
        live.progress = st.progress ?? live.progress ?? 15;
        if (st.status === 'completed') {
          this._pollTimers.delete(nodeId);
          live.status = 'completed';
          live.progress = 100;
          live.elapsed = st.elapsed || null;
          live.filename = (st.result && st.result.filename) || '';
          live.url = live.filename ? ('/v1/media/' + encodeURIComponent(live.filename)) : (st.url || '');
          if (st.thread_id) live.threadId = st.thread_id;

          const mergedFn = (st.result && st.result.merged_filename) || '';
          if (mergedFn && !this.nodes.some(x => x.isMerged && x.filename === mergedFn)) {
            const mId = `n_m_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
            const mNode = {
              id: mId,
              kind: 'video',
              status: 'completed',
              progress: 100,
              isMerged: true,
              x: live.x + (live.w || this.DEFAULT_W) + 96,
              y: live.y,
              w: this.DEFAULT_W,
              prompt: `自动拼接完整成片 · ${live.prompt.slice(0, 36)}`,
              filename: mergedFn,
              url: '/v1/media/' + encodeURIComponent(mergedFn),
              threadId: live.threadId,
              parentIds: [...(live.parentIds || []), live.id],
            };
            this.nodes.push(mNode);
            this.addEdge(live.id, mId, 'merge', '自动成片');
          }
          this.renderAll();
          this.scheduleSave();
          toast(`✓ 画布${kind === 'video' ? '视频' : '图片'}节点已生成完成`, 'ok');
          return;
        } else if (st.status === 'failed' || st.status === 'interrupted') {
          this._pollTimers.delete(nodeId);
          live.status = 'failed';
          live.error = st.error || st.status;
          live.needsInput = Boolean(st.needs_input);
          live.museReply = st.muse_reply || '';
          live.museChoices = Array.isArray(st.muse_choices) ? st.muse_choices : [];
          live.museThreadUrl = st.muse_thread_url || '';
          live.museAccountId = st.muse_account_id || '';
          this.renderAll();
          this.scheduleSave();
          if (live.needsInput) {
            toast('💬 Muse 停在生成前发起了确认/选项，可直接在画布卡片点击或一键 AI 续接', 'warn');
          } else {
            toast('画布节点生成失败：' + live.error, 'bad');
          }
          return;
        } else {
          live.status = st.status || 'processing';
          const pct = Math.max(8, Math.min(99, Number(live.progress || 10)));
          const el = document.querySelector(`.cv-node[data-nid="${CSS.escape(nodeId)}"]`);
          if (el) {
            const fill = el.querySelector('.cv-ghost-fill');
            if (fill) fill.style.width = `${pct}%`;
            const stEl = el.querySelector('.cv-ghost-status');
            if (stEl) {
              stEl.textContent = `${live.status === 'queued' ? '排队调度中…' : (kind === 'video' ? '正在生成视频…' : '正在绘制高清图片…')} (${pct}%)`;
            }
          }
        }
      } catch (e) {}
      if (this._pollTokens.get(nodeId) === token && this.boardId === boardAtStart && State.page === 'canvas') {
        this._pollTimers.set(nodeId, setTimeout(tick, 2600));
      }
    };
    this._pollTimers.set(nodeId, setTimeout(tick, 900));
  },

  stopAllPolls() {
    this._pollTimers.forEach(t => clearTimeout(t));
    this._pollTimers.clear();
    this._pollTokens.clear();
  },

  updateQueueBadge() {
    const badge = $('cvQueueBadge');
    if (!badge) return;
    const active = this.nodes.filter(n => n.status === 'queued' || n.status === 'processing').length;
    badge.hidden = active === 0;
    if (active > 0) {
      badge.innerHTML = `<span class="cv-spin"></span><span>${active} 个生成中</span>`;
    }
  },

  /* ========== Muse 原线程点击续接 / AI 自动决策 / AI 导演联动 ========== */
  replyNodeTaskCustom(nid) {
    const inp = $(`cvReplyIn_${nid}`);
    const val = (inp?.value || '').trim();
    if (!val) return toast('请先输入后续确认或修改指令', 'warn');
    this.replyNodeTask(nid, '', val, false);
  },

  async replyNodeTask(nid, choice = '', reply = '', autoResolve = false) {
    const node = this.nodes.find(n => n.id === nid);
    if (!node) return;
    if (!node.taskId) {
      return toast('该节点无原始任务 ID，请点「🎬 导演重写」或「换号重试」', 'warn');
    }
    node.status = 'processing';
    node.progress = 15;
    node.error = '';
    node.needsInput = false;
    this.renderAll();
    this.scheduleSave();
    try {
      const r = await api(`/admin/tasks/${encodeURIComponent(node.taskId)}/reply`, {
        method: 'POST',
        body: JSON.stringify({
          choice: choice || '',
          reply: reply || '',
          auto_resolve: Boolean(autoResolve),
        }),
      });
      const tip = r.in_same_thread
        ? `✓ 已在原 Muse 线程续接：${(r.resolved_reply || choice || '').slice(0, 36)}`
        : `✓ 已合并决策重新派发：${(r.resolved_reply || choice || '').slice(0, 36)}`;
      toast(r.reason ? `${tip}（${r.reason}）` : tip, 'ok');
      this.startPollNode(node.id, node.kind, node.taskId, this.boardId);
    } catch (e) {
      node.status = 'failed';
      node.error = e.message;
      this.renderAll();
      this.scheduleSave();
      toast('续接失败：' + e.message, 'bad');
    }
  },

  async sendNodeToDirector(nid) {
    const node = this.nodes.find(n => n.id === nid);
    if (!node) return;
    // 若当前点击的是失败的子节点，自动回链选中它的已完成父节点（确保续拍链绝不断开！）
    const readyParents = (node.parentIds || [])
      .map(pid => this.nodes.find(x => x.id === pid))
      .filter(x => x && x.filename && x.status === 'completed');
    const parentVid = readyParents.find(x => x.kind === 'video') || null;
    if (readyParents.length) {
      this.selectedIds = new Set(readyParents.map(x => x.id));
      if (node.kind === 'video') {
        this.kind = 'video';
        this.vidEditMode = parentVid ? 'extend_last_frame' : this.vidEditMode;
        this.setKind('video');
      }
      this.syncSelectionDom();
    }
    let lastFrameInfo = null;
    if (parentVid && parentVid.filename) {
      try {
        lastFrameInfo = await api(`/admin/media/${encodeURIComponent(parentVid.filename)}/extract-frame`, {
          method: 'POST',
          body: JSON.stringify({ position: 'last' }),
        });
      } catch (_) {}
    }
    if (typeof PromptStudio !== 'undefined' && PromptStudio.openWithNodeFix) {
      await PromptStudio.openWithNodeFix(node, parentVid || readyParents[0] || null, lastFrameInfo);
    }
  },

  async openDirectorForContinue(videoNodeId) {
    const vid = this.nodes.find(n => n.id === videoNodeId);
    if (!vid || !vid.filename) return toast('请先选中一个已生成完成的视频节点', 'warn');
    this.selectedIds = new Set([vid.id]);
    this.kind = 'video';
    this.vidEditMode = 'extend_last_frame';
    this.setKind('video');
    this.syncSelectionDom();
    toast('正在抽取视频尾帧交给 AI 导演参考…', 'ok');
    let frameInfo = null;
    try {
      frameInfo = await api(`/admin/media/${encodeURIComponent(vid.filename)}/extract-frame`, {
        method: 'POST',
        body: JSON.stringify({ position: 'last' }),
      });
    } catch (e) {
      toast('尾帧抽取失败（将改用文字上下文续写）：' + e.message, 'warn');
    }
    if (typeof PromptStudio !== 'undefined' && PromptStudio.openForVideoContinue) {
      await PromptStudio.openForVideoContinue(vid, frameInfo);
    }
  },

  async openDirectorForImageVision(imgNodeId) {
    const img = this.nodes.find(n => n.id === imgNodeId);
    if (!img || !img.filename) return;
    this.selectedIds = new Set([img.id]);
    this.syncSelectionDom();
    if (typeof PromptStudio !== 'undefined') {
      await PromptStudio.open();
      PromptStudio.attachedImages = [{
        filename: img.filename,
        url: img.url || ('/v1/media/' + encodeURIComponent(img.filename)),
        label: (img.prompt || img.filename).slice(0, 18),
      }];
      PromptStudio.renderAttachedImages();
      if ($('psModeSel')) {
        $('psModeSel').value = 'vision_fix';
        await PromptStudio._persistSessionMeta();
      }
      const inp = $('psInput');
      if (inp) {
        inp.value = '请仔细观察这张画布图片，帮我反推一份高度还原的电影级结构化提示词；也可以指出构图/光影可提升点并给出升级版提示词卡片：';
        inp.focus();
      }
      toast('👁 已将图片挂载给 AI 导演（看图反推/诊断模式）', 'ok');
    }
  },

  async retryNodeAsExtend(nid) {
    const node = this.nodes.find(n => n.id === nid);
    if (!node || node.status === 'queued' || node.status === 'processing') return;
    const parents = (node.parentIds || [])
      .map(id => this.nodes.find(x => x.id === id))
      .filter(x => x && x.filename && x.status === 'completed');
    if (!parents.length) {
      return this.retryNode(nid);
    }
    node.editMode = 'extend_last_frame';
    node.autoConcat = true;
    // 同步更新连线标签为「尾帧续拍」
    this.edges.forEach(e => {
      if (e.to === node.id) {
        e.kind = 'extend';
        e.label = '尾帧续拍';
      }
    });
    node.status = 'queued';
    node.progress = 8;
    node.error = '';
    node.needsInput = false;
    this.renderAll();
    this.scheduleSave();
    toast('⏭ 已切换为「尾帧无缝续拍」重新提交，完成后将自动拼接长视频…', 'ok');
    await this._submitNodeTask(node, parents);
  },

  getDirectorContext() {
    const parents = this.getSelectedReadyNodes();
    return {
      board_id: this.boardId,
      kind: this.kind,
      aspect_ratio: $('cvRatioSel')?.value || '',
      duration: this.kind === 'video' ? Number($('cvDurSel')?.value || 5) : 0,
      has_ref: parents.length > 0,
      ref_count: parents.length,
      ref_kind: parents.length === 1 ? parents[0].kind : (parents.length > 1 ? 'multi' : ''),
      edit_mode: this.vidEditMode || '',
      draft_prompt: ($('cvPromptInput')?.value || '').trim().slice(0, 800),
    };
  },

  applyDirectorPrompt(promptText, meta = {}, autoRun = false) {
    if (!promptText) return;
    if (meta.kind === 'image' || meta.kind === 'video') {
      this.setKind(meta.kind);
    }
    if (meta.aspect_ratio && $('cvRatioSel')) {
      $('cvRatioSel').value = meta.aspect_ratio;
    }
    if (meta.kind === 'video' && meta.duration && $('cvDurSel')) {
      const d = Number(meta.duration);
      $('cvDurSel').value = d >= 9 ? '10' : (d >= 7 ? '8' : '5');
    }
    // 若当前选中的是失败节点，自动回链到它对应的已完成父视频，绝不丢失续拍关系
    let readyParents = this.getSelectedReadyNodes();
    if (!readyParents.length && this.selectedIds.size === 1) {
      const only = this.nodes.find(x => x.id === Array.from(this.selectedIds)[0]);
      if (only && only.status === 'failed' && (only.parentIds || []).length) {
        const pReady = only.parentIds
          .map(pid => this.nodes.find(x => x.id === pid))
          .filter(x => x && x.filename && x.status === 'completed');
        if (pReady.length) {
          this.selectedIds = new Set(pReady.map(x => x.id));
          this.syncSelectionDom();
          readyParents = pReady;
        }
      }
    }
    const inp = $('cvPromptInput');
    if (inp) {
      inp.value = promptText;
      this._syncPromptCounter();
      if (inp.getBoundingClientRect().height < 110) {
        inp.style.height = '130px';
        localStorage.setItem(CV_PROMPT_H_STORE, '130');
        this._syncExpandBtn(130);
      }
      inp.focus();
    }
    if (autoRun) {
      const isVidContinue = (meta.kind || this.kind) === 'video' && readyParents.length === 1 && readyParents[0].kind === 'video';
      if (isVidContinue) {
        toast(this.vidEditMode === 'extend_last_frame'
          ? '⏭ 正在基于上一视频尾帧无缝续拍下一段（完成后自动拼接）…'
          : '✏️ 正在基于上一视频提交修改生成…', 'ok');
      } else {
        toast('⚡ 已应用导演提示词并立即派发画布生成', 'ok');
      }
      this.generate({
        prompt: promptText,
        kind: meta.kind || this.kind,
        parents: readyParents.length ? readyParents : undefined,
      });
    } else {
      toast('✓ 提示词与画幅参数已填入画布创作台', 'ok');
    }
  },

  async importDirectorStoryboard(cards = [], autoRun = false) {
    if (!cards.length) return;
    const basePos = this._calcNextNodePos([]);
    const stepX = (this.DEFAULT_W || 300) + 64;
    if (!autoRun) {
      this.pushHistory();
      cards.forEach((c, idx) => {
        const nId = `n_sb_${Date.now()}_${idx}_${Math.random().toString(36).slice(2, 5)}`;
        this.nodes.push({
          id: nId,
          kind: 'note',
          status: 'completed',
          x: Math.round(basePos.x + idx * (this.NOTE_W + 44)),
          y: Math.round(basePos.y),
          w: this.NOTE_W,
          prompt: `【${c.title || ('镜头 ' + (idx + 1))} · ${c.aspect_ratio || ''}${c.duration ? ' · ' + c.duration + 's' : ''}】\n${c.prompt}`,
          parentIds: [],
        });
      });
      this.renderAll();
      this.scheduleSave();
      this.fitView();
      toast(`✓ 已将 ${cards.length} 个分镜存为画布便签卡`, 'ok');
      return;
    }
    this.pushHistory();
    const createdNodes = [];
    cards.forEach((c, idx) => {
      const nId = `n_${Date.now()}_${idx}_${Math.random().toString(36).slice(2, 5)}`;
      const node = {
        id: nId,
        kind: c.kind === 'image' ? 'image' : 'video',
        status: 'queued',
        progress: 6,
        x: Math.round(basePos.x + idx * stepX),
        y: Math.round(basePos.y),
        w: this.DEFAULT_W,
        prompt: c.prompt,
        aspectRatio: c.aspect_ratio || ($('cvRatioSel')?.value || ''),
        duration: c.kind === 'image' ? 0 : (Number(c.duration) || Number($('cvDurSel')?.value || 5)),
        editMode: 'create',
        accountId: $('cvAccSel')?.value || '',
        parentIds: [],
      };
      this.nodes.push(node);
      createdNodes.push(node);
    });
    this.renderAll();
    this.scheduleSave();
    this.fitView();
    toast(`🚀 正在并行派发 ${createdNodes.length} 个连续分镜任务（防封轮换调度）…`, 'ok');
    await Promise.all(createdNodes.map(n => this._submitNodeTask(n, [])));
  },

  /* ========== 节点快捷动作 ========== */
  async retryNode(nid) {
    const node = this.nodes.find(n => n.id === nid);
    if (!node || node.status === 'queued' || node.status === 'processing') return;
    const parents = (node.parentIds || []).map(id => this.nodes.find(x => x.id === id)).filter(x => x && x.filename);
    node.status = 'queued';
    node.progress = 8;
    node.error = '';
    this.renderAll();
    this.scheduleSave();
    await this._submitNodeTask(node, parents);
  },

  async branchVariation(nid) {
    const node = this.nodes.find(n => n.id === nid);
    if (!node) return;
    const parents = (node.parentIds || []).map(id => this.nodes.find(x => x.id === id)).filter(x => x && x.filename);
    await this.generate({
      kind: node.kind,
      prompt: node.prompt,
      parents: parents.length ? parents : [node],
      aspectRatio: node.aspectRatio || '',
      duration: node.duration || 0,
      count: 1,
    });
  },

  async extractCurrentFrameNode(nid) {
    const el = document.querySelector(`.cv-node[data-nid="${CSS.escape(nid)}"] video`);
    const curSec = (el && Number.isFinite(el.currentTime) && el.currentTime > 0.05) ? el.currentTime.toFixed(2) : 'last';
    await this.extractFrameNode(nid, curSec);
  },

  async extractFrameNode(nid, position = 'last') {
    const src = this.nodes.find(n => n.id === nid);
    if (!src || !src.filename) return;
    const originBoardId = this.boardId;
    const labelTxt = position === 'last' ? '尾帧' : `${position}s 帧`;
    toast(`正在离线抽取高清 ${labelTxt} PNG…`);
    try {
      const r = await api(`/admin/media/${encodeURIComponent(src.filename)}/extract-frame`, {
        method: 'POST',
        body: JSON.stringify({ position }),
      });
      if (this.boardId !== originBoardId) return;
      this.pushHistory();
      const liveSrc = this.nodes.find(n => n.id === nid) || src;
      const pos = this._calcNextNodePos([liveSrc]);
      const fnId = `n_f_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
      this.nodes.push({
        id: fnId,
        kind: 'image',
        status: 'completed',
        progress: 100,
        x: pos.x,
        y: pos.y,
        w: this.DEFAULT_W,
        prompt: `${labelTxt}提取 · ${liveSrc.prompt.slice(0, 32)}`,
        filename: r.filename,
        url: r.url,
        threadId: liveSrc.threadId || '',
        parentIds: [liveSrc.id],
      });
      this.addEdge(liveSrc.id, fnId, 'frame', position === 'last' ? '抽尾帧' : `截 ${position}s`);
      this.selectedIds = new Set([fnId]);
      this.renderAll();
      this.scheduleSave();
      toast(`✓ 已离线抽取纯净 ${labelTxt} 到画布，可直接「改图」或「转视频」`, 'ok');
    } catch (e) {
      toast('抽帧失败：' + e.message, 'bad');
    }
  },

  async mergeVideos() {
    let vids = this.getSelectedReadyNodes().filter(n => n.kind === 'video');
    if (vids.length < 2) {
      vids = this.nodes
        .filter(n => n.kind === 'video' && n.status === 'completed' && n.filename && !n.isMerged)
        .sort((a, b) => a.x - b.x || a.y - b.y);
    }
    if (vids.length < 2) {
      return toast('请先在画布上生成或导入至少 2 段视频（可按 Shift 多选指定合并顺序）', 'warn');
    }
    const originBoardId = this.boardId;
    toast(`正在离线无缝合并 ${vids.length} 段视频…`);
    try {
      const r = await api('/admin/media/concat', {
        method: 'POST',
        body: JSON.stringify({ names: vids.map(v => v.filename) }),
      });
      if (this.boardId !== originBoardId) return;
      this.pushHistory();
      const pos = this._calcNextNodePos(vids);
      const mId = `n_m_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
      this.nodes.push({
        id: mId,
        kind: 'video',
        status: 'completed',
        progress: 100,
        isMerged: true,
        x: pos.x,
        y: pos.y,
        w: this.DEFAULT_W,
        prompt: `离线合并完整成片（共 ${vids.length} 个分镜）`,
        filename: r.filename,
        url: r.url,
        parentIds: vids.map(v => v.id),
      });
      vids.forEach((v, i) => this.addEdge(v.id, mId, 'merge', `镜头 ${i + 1}`));
      this.selectedIds = new Set([mId]);
      this.renderAll();
      this.scheduleSave();
      toast(`✓ 已合并 ${vids.length} 段视频并添加到画布`, 'ok');
    } catch (e) {
      toast('视频合并失败：' + e.message, 'bad');
    }
  },

  async enhancePrompt() {
    const inp = $('cvPromptInput');
    const raw = (inp && inp.value || '').trim();
    if (!raw) return toast('请先输入一句简短想法再点扩写', 'warn');
    if (this.enhancing) return;
    this.enhancing = true;
    const btn = $('cvEnhanceBtn');
    if (btn) { btn.disabled = true; btn.textContent = '扩写中…'; }
    try {
      const ratio = $('cvRatioSel')?.value || '';
      const dur = this.kind === 'video' ? Number($('cvDurSel')?.value || 5) : 0;
      const r = await api('/admin/canvas/enhance-prompt', {
        method: 'POST',
        body: JSON.stringify({
          prompt: raw,
          kind: this.kind,
          edit_mode: this.vidEditMode,
          aspect_ratio: ratio,
          duration: dur || null,
          has_ref: this.getSelectedReadyNodes().length > 0,
        }),
      });
      if (r.prompt && inp) {
        inp.value = r.prompt;
        this._syncPromptCounter();
        // 扩写后若当前编辑框较矮，自动适度撑高便于审阅
        if (inp.getBoundingClientRect().height < 110) {
          inp.style.height = '130px';
          localStorage.setItem(CV_PROMPT_H_STORE, '130');
          this._syncExpandBtn(130);
        }
        const srcLabel = r.model ? `（${r.provider || ''} · ${r.model}${r.score ? ` · ${r.score}分` : ''}）` : '';
        toast(`✓ 已按当前画幅与时长优化为电影级提示词${srcLabel}`, 'ok');
      }
    } catch (e) {
      toast('扩写失败：' + e.message, 'bad');
    } finally {
      this.enhancing = false;
      if (btn) { btn.disabled = false; btn.textContent = '✨ 扩写'; }
    }
  },

  deleteNode(nid) {
    this.pushHistory();
    if (this._pollTimers.has(nid)) {
      clearInterval(this._pollTimers.get(nid));
      this._pollTimers.delete(nid);
    }
    this.nodes = this.nodes.filter(n => n.id !== nid);
    this.edges = this.edges.filter(e => e.from !== nid && e.to !== nid);
    this.selectedIds.delete(nid);
    this.renderAll();
    this.scheduleSave();
  },

  deleteSelectedNodes() {
    if (!this.selectedIds.size) return;
    this.pushHistory();
    const ids = new Set(this.selectedIds);
    ids.forEach(id => {
      if (this._pollTimers.has(id)) {
        clearInterval(this._pollTimers.get(id));
        this._pollTimers.delete(id);
      }
    });
    this.nodes = this.nodes.filter(n => !ids.has(n.id));
    this.edges = this.edges.filter(e => !ids.has(e.from) && !ids.has(e.to));
    this.selectedIds.clear();
    this.renderAll();
    this.scheduleSave();
  },

  previewNode(nid) {
    const n = this.nodes.find(x => x.id === nid);
    if (!n || !n.filename) return;
    const url = '/v1/media/' + encodeURIComponent(n.filename);
    openModal({
      title: n.kind === 'video' ? '视频高清预览' : '图片超清大图预览',
      wide: true,
      body: `
        ${n.kind === 'video'
          ? `<video src="${esc(url)}" controls autoplay style="width:100%;max-height:66vh;border-radius:10px;background:#0f172a"></video>`
          : `<img src="${esc(url)}" alt="" style="width:100%;max-height:66vh;object-fit:contain;border-radius:10px">`}
        ${n.prompt ? `<div class="preview-item mt-3" style="font-size:12.5px;line-height:1.6;white-space:pre-wrap;word-break:break-word">${esc(n.prompt)}</div>` : ''}`,
      footer: `
        ${n.prompt ? `<button type="button" class="btn-ghost btn-sm" id="cvPvFill">↩ 填入提示词</button>` : ''}
        <a class="btn-ghost btn-sm" href="${esc(url)}" download="${esc(n.filename)}" style="text-decoration:none">下载原文件</a>
        <button type="button" class="btn-primary btn-sm" data-close>关闭</button>`,
      onMount(ov, closeFn) {
        ov.querySelector('[data-close]').onclick = closeFn;
        const fBtn = ov.querySelector('#cvPvFill');
        if (fBtn) fBtn.onclick = () => { closeFn(); Canvas.fillPromptFromNode(nid); };
      },
    });
  },

  /* ========== 智能血缘树自动整齐排版 ========== */
  autoLayout() {
    if (!this.nodes.length) return;
    this.pushHistory();
    const depthMap = new Map();
    const incoming = new Map();
    this.nodes.forEach(n => incoming.set(n.id, []));
    this.edges.forEach(e => {
      if (incoming.has(e.to)) incoming.get(e.to).push(e.from);
    });
    const calcDepth = (id, stack = new Set()) => {
      if (depthMap.has(id)) return depthMap.get(id);
      if (stack.has(id)) return 0;
      stack.add(id);
      const parents = incoming.get(id) || [];
      const d = parents.length ? (Math.max(...parents.map(p => calcDepth(p, stack))) + 1) : 0;
      depthMap.set(id, d);
      return d;
    };
    this.nodes.forEach(n => calcDepth(n.id));
    const cols = new Map();
    this.nodes.forEach(n => {
      const col = depthMap.get(n.id) || 0;
      if (!cols.has(col)) cols.set(col, []);
      cols.get(col).push(n);
    });
    const colGap = this.DEFAULT_W + 96;
    const rowGap = 350;
    Array.from(cols.keys()).sort((a, b) => a - b).forEach(col => {
      const list = cols.get(col);
      list.forEach((n, idx) => {
        n.x = 60 + col * colGap;
        n.y = 60 + idx * rowGap;
      });
    });
    this.renderAll();
    this.fitView();
    this.scheduleSave();
    toast('✓ 已按创作演化链自动整齐排版', 'ok');
  },

  /* ========== 本地上传 / 粘贴入图 / 媒体库抽屉 ========== */
  async uploadLocalFiles(files, startX = null, startY = null) {
    const originBoardId = this.boardId;
    let offset = 0;
    let pushed = false;
    for (const file of files.slice(0, 6)) {
      try {
        const fd = new FormData();
        fd.append('file', file);
        const headers = {};
        if (State.key) headers['Authorization'] = 'Bearer ' + State.key;
        const resp = await fetch('/admin/media/upload', { method: 'POST', headers, body: fd });
        const r = await resp.json();
        if (!resp.ok) throw new Error(r.detail || `HTTP ${resp.status}`);
        if (this.boardId !== originBoardId) return;
        if (!pushed) {
          this.pushHistory();
          pushed = true;
        }
        const pos = (startX !== null && startY !== null)
          ? { x: Math.round(startX + offset * (this.DEFAULT_W + 40)), y: Math.round(startY) }
          : this._calcNextNodePos([]);
        offset += 1;
        const nId = `n_u_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
        this.nodes.push({
          id: nId,
          kind: r.kind,
          status: 'completed',
          progress: 100,
          isUpload: true,
          x: pos.x,
          y: pos.y,
          w: this.DEFAULT_W,
          prompt: file.name || '剪贴板图片',
          filename: r.filename,
          url: r.url,
          parentIds: [],
        });
        this.selectedIds = new Set([nId]);
      } catch (e) {
        toast(`上传 ${file.name || '素材'} 失败：${e.message}`, 'bad');
      }
    }
    if (this.boardId !== originBoardId) return;
    if (offset > 0) {
      this.renderAll();
      this.scheduleSave();
      toast(`✓ 已导入 ${offset} 个高清素材到画布`, 'ok');
    }
  },

  onUploadInput(input) {
    const files = Array.from(input.files || []);
    if (files.length) this.uploadLocalFiles(files);
    input.value = '';
  },

  async toggleMediaDrawer() {
    const drawer = $('cvMediaDrawer');
    if (!drawer) return;
    drawer.hidden = !drawer.hidden;
    if (drawer.hidden) return;
    const grid = $('cvDrawerGrid');
    if (grid) grid.innerHTML = '<div class="text-muted" style="grid-column:1/-1;padding:18px;text-align:center;font-size:12px">加载媒体库…</div>';
    try {
      const d = await api('/admin/media');
      const items = (d.media || d.files || []).slice(0, 60);
      if (!items.length) {
        grid.innerHTML = '<div class="text-muted" style="grid-column:1/-1;padding:18px;text-align:center;font-size:12px">媒体库暂无素材</div>';
        return;
      }
      grid.innerHTML = items.map(m => {
        const name = m.name || m.filename || '';
        const isVid = m.kind === 'video' || /\.(mp4|webm|mov)$/i.test(name);
        const url = '/v1/media/' + encodeURIComponent(name);
        return `
          <div class="cv-drawer-item" onclick="Canvas.addMediaFromLibrary(${escJsAttr(name)}, ${isVid}, ${escJsAttr(m.prompt || name)}, ${escJsAttr(m.task_id || '')})">
            ${isVid ? `<video src="${esc(url)}" muted preload="metadata"></video>` : `<img src="${esc(url)}" alt="" loading="lazy">`}
            <div class="cv-drawer-cap">${isVid ? '🎬 ' : '🖼 '}${esc(m.prompt || name)}</div>
          </div>`;
      }).join('');
    } catch (e) {
      if (grid) grid.innerHTML = `<div style="grid-column:1/-1;padding:14px;color:var(--danger);font-size:12px">加载失败：${esc(e.message)}</div>`;
    }
  },

  addMediaFromLibrary(filename, isVideo, promptTxt = '', taskId = '') {
    this.pushHistory();
    const pos = this._calcNextNodePos([]);
    const nId = `n_lib_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
    this.nodes.push({
      id: nId,
      kind: isVideo ? 'video' : 'image',
      status: 'completed',
      progress: 100,
      x: pos.x,
      y: pos.y,
      w: this.DEFAULT_W,
      prompt: promptTxt || filename,
      filename,
      url: '/v1/media/' + encodeURIComponent(filename),
      taskId: taskId || '',
      parentIds: [],
    });
    this.selectedIds = new Set([nId]);
    this.renderAll();
    this.scheduleSave();
    toast('✓ 已添加到画布，可直接修改、转视频或续拍', 'ok');
  },

  async openWithMedia(filename, isVideo, promptTxt = '', taskId = '') {
    goPage('canvas');
    history.replaceState({}, '', '#canvas');
    await this.load();
    this.addMediaFromLibrary(filename, isVideo, promptTxt, taskId);
    this.fitView();
  },

  applyQuickPrompt(kind, text) {
    this.setKind(kind);
    const inp = $('cvPromptInput');
    if (inp) {
      inp.value = text;
      inp.focus();
      this._syncPromptCounter();
    }
  },
};
