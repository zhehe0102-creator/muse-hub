/* =========================================================================
   Muse Hub · AI 导演提示词工坊 + 外部多模型 API 中心 (prompt_studio.js)
   ========================================================================= */

const PromptStudio = {
  isOpen: false,
  isFullscreen: false,
  sidebarOpen: false,
  memoryOpen: false,
  paramsOpen: false,
  favOpen: false,
  streaming: false,
  _abortCtrl: null,
  _metaLoaded: false,
  _drawerWidthKey: 'muse_ps_drawer_w',
  _wasOpenKey: 'muse_ps_was_open',
  _favStoreKey: 'muse_ps_fav_prompts_v1',
  _pinnedParamsKey: 'muse_ps_pinned_params_v1',
  _pinEnabledKey: 'muse_ps_pin_params_enabled',
  _shortcutBound: false,
  _scrollBound: false,

  modes: [],
  providers: [],
  defaults: {},
  defaultParams: null,
  presets: [],

  sessions: [],
  currentSession: null,
  attachedImages: [], // [{filename, url, label}]
  lastOptimizeResult: null,
  _lastCardStore: [], // 按渲染顺序缓存提示词卡片供一键调用

  /* ========== 初始化与抽屉开关 ========== */
  init() {
    this._bindResizeHandle();
    this._bindGlobalShortcut();
    this._bindMessageScroll();
    const savedW = Number(localStorage.getItem(this._drawerWidthKey) || 0);
    const drawer = $('psDrawer');
    if (drawer && savedW >= 360 && savedW <= 860) {
      drawer.style.width = `${savedW}px`;
    }
    this._syncCanvasOffset();
  },

  _bindMessageScroll() {
    const box = $('psMessages');
    if (!box || this._scrollBound) return;
    this._scrollBound = true;
    box.addEventListener('scroll', () => {
      const btn = $('psScrollBottomBtn');
      if (!btn) return;
      const dist = box.scrollHeight - box.scrollTop - box.clientHeight;
      btn.hidden = dist < 110;
    }, { passive: true });
  },

  _isNearBottom() {
    const box = $('psMessages');
    if (!box) return true;
    return (box.scrollHeight - box.scrollTop - box.clientHeight) < 110;
  },

  _scrollMessagesToBottom(force = false) {
    const box = $('psMessages');
    if (!box) return;
    if (force || this._isNearBottom()) {
      box.scrollTop = box.scrollHeight;
      const btn = $('psScrollBottomBtn');
      if (btn) btn.hidden = true;
    } else {
      const btn = $('psScrollBottomBtn');
      if (btn) btn.hidden = false;
    }
  },

  scrollToBottomNow() {
    this._scrollMessagesToBottom(true);
  },

  _bindGlobalShortcut() {
    if (this._shortcutBound) return;
    this._shortcutBound = true;
    document.addEventListener('keydown', (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === '/' && State.page === 'canvas') {
        e.preventDefault();
        this.toggle();
      }
    });
  },

  _syncCanvasOffset() {
    const page = $('page-canvas');
    const drawer = $('psDrawer');
    if (!page) return;
    if (this.isOpen && !this.isFullscreen && drawer) {
      const w = Math.round(drawer.getBoundingClientRect().width || parseInt(drawer.style.width, 10) || 440);
      page.style.setProperty('--ps-drawer-w', `${w}px`);
      page.classList.add('ps-open');
    } else {
      page.classList.remove('ps-open');
      page.style.removeProperty('--ps-drawer-w');
    }
  },

  _bindResizeHandle() {
    const handle = $('psResizeEdge');
    const drawer = $('psDrawer');
    if (!handle || !drawer || handle._bound) return;
    handle._bound = true;
    handle.addEventListener('pointerdown', (e) => {
      if (this.isFullscreen) return;
      e.preventDefault();
      const startX = e.clientX;
      const startW = drawer.getBoundingClientRect().width;
      const onMove = (ev) => {
        const maxW = Math.max(360, window.innerWidth - 280);
        const minW = Math.min(360, maxW);
        const nextW = Math.round(Math.max(minW, Math.min(maxW, startW + (startX - ev.clientX))));
        drawer.style.width = `${nextW}px`;
        this._syncCanvasOffset();
      };
      const onUp = () => {
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
        window.removeEventListener('pointercancel', onUp);
        window.removeEventListener('blur', onUp);
        const w = Math.round(drawer.getBoundingClientRect().width);
        localStorage.setItem(this._drawerWidthKey, String(w));
        this._syncCanvasOffset();
      };
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
      window.addEventListener('pointercancel', onUp);
      window.addEventListener('blur', onUp);
    });
  },

  async open(opts = {}) {
    this.init();
    const drawer = $('psDrawer');
    if (!drawer) return;
    drawer.hidden = false;
    this.isOpen = true;
    localStorage.setItem(this._wasOpenKey, '1');
    this._syncCanvasOffset();
    this.syncCanvasContextBanner();
    const btn = $('cvDirectorBtn');
    if (btn) btn.classList.add('primary');
    await this.loadMeta();
    const canvasId = (typeof Canvas !== 'undefined' && Canvas.boardId) ? Canvas.boardId : '';
    await this.loadSessions(canvasId);
    if (!this.currentSession || opts.forceResume) {
      await this.resumeSession(canvasId);
    } else {
      this.renderSession();
    }
    if (opts.prefill) {
      const inp = $('psInput');
      if (inp) {
        inp.value = opts.prefill;
        inp.focus();
      }
    }
    if (opts.autoSend && opts.prefill) {
      await this.sendMessage(opts.prefill);
    }
  },

  close() {
    const drawer = $('psDrawer');
    if (drawer) drawer.hidden = true;
    this.isOpen = false;
    localStorage.setItem(this._wasOpenKey, '0');
    this._syncCanvasOffset();
    const btn = $('cvDirectorBtn');
    if (btn) btn.classList.remove('primary');
  },

  syncCanvasContextBanner() {
    const banner = $('psCtxBanner');
    const selReady = (typeof Canvas !== 'undefined' && Canvas.getSelectedReadyNodes) ? Canvas.getSelectedReadyNodes() : [];
    const ctx = (typeof Canvas !== 'undefined' && Canvas.getDirectorContext) ? Canvas.getDirectorContext() : {};
    const hasVid = selReady.some(n => n.kind === 'video');
    const hasImg = selReady.some(n => n.kind === 'image');

    const anchorTxt = ctx.anchor_count ? ` · <b style="color:#b45309">📌 ${ctx.anchor_count}锚点锁图</b>` : '';
    if (banner) {
      if (selReady.length === 1 && hasVid) {
        const v = selReady[0];
        const modeTxt = ctx.edit_mode === 'extend_last_frame' ? '⏭ 尾帧续拍（自动拼成长视频）' : '✏️ 原视频直改';
        banner.innerHTML = `<span class="ps-ctx-dot is-vid"></span><span>已联动视频「${esc((v.prompt || v.filename).slice(0, 14))}」· <b>${modeTxt}</b>${anchorTxt}</span>`;
      } else if (selReady.length === 1 && hasImg) {
        const im = selReady[0];
        banner.innerHTML = `<span class="ps-ctx-dot is-img"></span><span>已联动图片「${esc((im.prompt || im.filename).slice(0, 14))}」· ${ctx.kind === 'video' ? '🎬 图生视频' : '✏️ 改图参考'}${anchorTxt}</span>`;
      } else if (selReady.length > 1) {
        banner.innerHTML = `<span class="ps-ctx-dot is-img"></span><span>已联动 <b>${selReady.length} 个画布素材</b> · ${ctx.edit_mode === 'start_end_frame' ? '🎯 首尾帧过渡' : '多素材融合'}${anchorTxt}</span>`;
      } else {
        const kTxt = ctx.kind === 'video' ? `🎬 全新视频` : `🎨 全新生图`;
        const meta = [ctx.aspect_ratio || '默认比例', ctx.kind === 'video' && ctx.duration ? `${ctx.duration}s` : ''].filter(Boolean).join(' · ');
        banner.innerHTML = `<span class="ps-ctx-dot"></span><span>画布同步：${kTxt}（${esc(meta)}）${anchorTxt}</span>`;
      }
    }

    // 实时同步已渲染卡片的主按钮文案，让用户随时清楚点击是“续接视频”还是“全新生成”
    document.querySelectorAll('.ps-card-run-btn').forEach(btn => {
      const cardKind = btn.dataset.cardKind || 'video';
      btn.textContent = (cardKind === 'video' && hasVid) ? '⏭ 续接视频生成' : '⚡ 直接生成';
    });
  },

  toggle() {
    if (this.isOpen) this.close();
    else this.open();
  },

  toggleFullscreen() {
    this.isFullscreen = !this.isFullscreen;
    const drawer = $('psDrawer');
    if (drawer) drawer.classList.toggle('ps-fullscreen', this.isFullscreen);
    if (this.isFullscreen) {
      this.sidebarOpen = true;
      const sb = $('psSidebar');
      if (sb) sb.hidden = false;
    }
    this._syncCanvasOffset();
    const btn = $('psFullBtn');
    if (btn) btn.textContent = this.isFullscreen ? '⤡' : '⤢';
  },

  toggleSidebar() {
    this.sidebarOpen = !this.sidebarOpen;
    const sb = $('psSidebar');
    if (sb) sb.hidden = !this.sidebarOpen;
    const btn = $('psHistBtn');
    if (btn) btn.classList.toggle('on', this.sidebarOpen);
  },

  toggleMemoryPanel() {
    this.memoryOpen = !this.memoryOpen;
    if (this.memoryOpen) { this._closeSubPanels('memory'); }
    const p = $('psMemoryPanel');
    if (p) p.hidden = !this.memoryOpen;
    const btn = $('psMemBtn');
    if (btn) btn.classList.toggle('on', this.memoryOpen);
  },

  toggleParamsPanel() {
    this.paramsOpen = !this.paramsOpen;
    if (this.paramsOpen) { this._closeSubPanels('params'); this._syncParamsDom(); }
    const p = $('psParamsPanel');
    if (p) p.hidden = !this.paramsOpen;
    const btn = $('psParamsBtn');
    if (btn) btn.classList.toggle('on', this.paramsOpen);
    this._renderParamSummaryPill(this._getCurrentParams());
  },

  toggleFavPanel() {
    this.favOpen = !this.favOpen;
    if (this.favOpen) { this._closeSubPanels('fav'); this.renderFavorites(); }
    const p = $('psFavPanel');
    if (p) p.hidden = !this.favOpen;
    const btn = $('psFavBtn');
    if (btn) btn.classList.toggle('on', this.favOpen);
  },

  _closeSubPanels(except = '') {
    if (except !== 'memory') {
      this.memoryOpen = false;
      if ($('psMemoryPanel')) $('psMemoryPanel').hidden = true;
      if ($('psMemBtn')) $('psMemBtn').classList.remove('on');
    }
    if (except !== 'params') {
      this.paramsOpen = false;
      if ($('psParamsPanel')) $('psParamsPanel').hidden = true;
      if ($('psParamsBtn')) $('psParamsBtn').classList.remove('on');
    }
    if (except !== 'fav') {
      this.favOpen = false;
      if ($('psFavPanel')) $('psFavPanel').hidden = true;
      if ($('psFavBtn')) $('psFavBtn').classList.remove('on');
    }
  },

  _isParamsPinned() {
    return localStorage.getItem(this._pinEnabledKey) !== '0';
  },

  _loadPinnedParams() {
    try {
      const raw = JSON.parse(localStorage.getItem(this._pinnedParamsKey) || 'null');
      return (raw && typeof raw === 'object') ? raw : null;
    } catch (_) {
      return null;
    }
  },

  _savePinnedParams(paramsObj) {
    try {
      if (paramsObj && typeof paramsObj === 'object') {
        localStorage.setItem(this._pinnedParamsKey, JSON.stringify(paramsObj));
      }
    } catch (_) {}
  },

  togglePinParams(flag) {
    const on = Boolean(flag);
    localStorage.setItem(this._pinEnabledKey, on ? '1' : '0');
    if (on) {
      const cur = this._getCurrentParams();
      this._savePinnedParams(cur);
      api('/admin/prompt-studio/default-params', {
        method: 'PUT',
        body: JSON.stringify({ params: cur }),
      }).catch(() => {});
      toast('📌 已全局固定当前导演参数（刷新、新建对话或切换画布均永久保持）', 'ok');
    } else {
      toast('已取消全局固定（各对话将分别独立记忆参数）', 'ok');
    }
    this._renderParamSummaryPill(this._getCurrentParams());
  },

  _getCurrentParams() {
    const pinned = this._isParamsPinned() ? this._loadPinnedParams() : null;
    const base = {
      ...(this.defaultParams || {}),
      ...((this.currentSession && this.currentSession.params) || {}),
      ...(pinned || {}),
    };
    const defaultEnh = ['anti_conflict', 'muse_stability', 'optics', 'physics', 'de_ai'];
    return {
      reasoning_effort: base.reasoning_effort || 'auto',
      temperature: base.temperature ?? 0.7,
      max_tokens: base.max_tokens ?? 8192,
      context_turns: base.context_turns ?? 16,
      output_lang: base.output_lang || 'zh',
      prompt_detail: base.prompt_detail || 'standard',
      target_chars: Number(base.target_chars || 0),
      variant_count: Number(base.variant_count || 1),
      prompt_style: base.prompt_style || 'auto',
      prompt_enhancers: Array.isArray(base.prompt_enhancers) ? [...base.prompt_enhancers] : defaultEnh,
      custom_system: base.custom_system || '',
    };
  },

  _syncParamsDom() {
    const pr = this._getCurrentParams();
    if ($('psPinParamsChk')) $('psPinParamsChk').checked = this._isParamsPinned();
    document.querySelectorAll('#psEffortSeg button').forEach(b => {
      b.classList.toggle('on', b.dataset.eff === pr.reasoning_effort);
    });
    const qSel = $('psQuickEffortSel');
    if (qSel) {
      qSel.value = pr.reasoning_effort;
      qSel.classList.toggle('is-high', pr.reasoning_effort === 'high');
      qSel.classList.toggle('is-active', pr.reasoning_effort === 'low' || pr.reasoning_effort === 'medium');
    }
    if ($('psTempRange')) $('psTempRange').value = String(pr.temperature);
    if ($('psTempVal')) $('psTempVal').textContent = Number(pr.temperature).toFixed(2);
    if ($('psLangSel')) $('psLangSel').value = pr.output_lang;
    if ($('psDetailSel')) $('psDetailSel').value = pr.prompt_detail;
    if ($('psMaxTokSel')) $('psMaxTokSel').value = String(pr.max_tokens);
    if ($('psTurnsSel')) $('psTurnsSel').value = String(pr.context_turns);
    if ($('psStyleSel')) $('psStyleSel').value = pr.prompt_style || 'auto';
    if ($('psVariantSel')) $('psVariantSel').value = String(pr.variant_count || 1);
    if ($('psTargetCharsInput')) $('psTargetCharsInput').value = String(pr.target_chars || 0);
    document.querySelectorAll('#psCharChips button').forEach(b => {
      b.classList.toggle('on', Number(b.dataset.chars || 0) === Number(pr.target_chars || 0));
    });
    const enhSet = new Set(pr.prompt_enhancers || []);
    document.querySelectorAll('#psEnhancerChips button').forEach(b => {
      b.classList.toggle('on', enhSet.has(b.dataset.enh));
    });
    if ($('psCustomSysInput')) $('psCustomSysInput').value = pr.custom_system || '';
    this._renderParamSummaryPill(pr);
  },

  _renderParamSummaryPill(pr) {
    const pill = $('psParamSummaryPill');
    if (!pill) return;
    const detMap = {
      concise: '简洁(70~140字)',
      standard: '电影标准(140~260字)',
      cinematic: '导演详稿(260~520字)',
      master: '大师精雕(520~850字)',
      epic: '史诗全案(850~1600字)',
      custom: `目标 ${pr.target_chars} 字`,
    };
    const lenLabel = pr.target_chars > 0 ? `🎯 目标 ${pr.target_chars} 字` : (detMap[pr.prompt_detail] || '电影标准');
    const tokK = Math.round((pr.max_tokens || 8192) / 1024);
    const enhCnt = (pr.prompt_enhancers || []).length;
    const varTxt = pr.variant_count > 1 ? ` · ${pr.variant_count}版` : '';
    const langTxt = pr.output_lang === 'en' ? ' · EN' : (pr.output_lang === 'bilingual' ? ' · 双语' : '');
    const pinTxt = this._isParamsPinned() ? '📌 ' : '';
    pill.innerHTML = `<span>${pinTxt}🎛 ${esc(lenLabel)} · ${tokK}K输出${varTxt}${langTxt} · <b>${enhCnt}项增强</b></span><span>${this.paramsOpen ? '收起 ▲' : '调参数 ▾'}</span>`;
  },

  async applyParamPreset(name) {
    if (!this.currentSession) return;
    const presets = {
      cinema_steady: {
        label: '🎬 电影稳拍套组',
        mode: 'video',
        params: {
          reasoning_effort: 'high',
          temperature: 0.65,
          max_tokens: 16384,
          context_turns: 24,
          output_lang: 'zh',
          prompt_detail: 'cinematic',
          target_chars: 0,
          variant_count: 1,
          prompt_style: 'film_realistic',
          prompt_enhancers: ['muse_stability', 'audio_anchor', 'anti_conflict', 'single_cam', 'optics', 'physics', 'de_ai', 'timeline', 'lock_subject'],
        },
      },
      safe_fast: {
        label: '⚡ 极速零翻车套组',
        mode: 'video',
        params: {
          reasoning_effort: 'low',
          temperature: 0.45,
          max_tokens: 8192,
          context_turns: 16,
          output_lang: 'zh',
          prompt_detail: 'concise',
          target_chars: 0,
          variant_count: 1,
          prompt_style: 'auto',
          prompt_enhancers: ['anti_conflict', 'muse_stability', 'single_cam', 'de_ai'],
        },
      },
      master_detail: {
        label: '💎 大师800字超详套组',
        mode: 'video',
        params: {
          reasoning_effort: 'high',
          temperature: 0.72,
          max_tokens: 32768,
          context_turns: 24,
          output_lang: 'zh',
          prompt_detail: 'custom',
          target_chars: 800,
          variant_count: 1,
          prompt_style: 'auto',
          prompt_enhancers: ['muse_stability', 'audio_anchor', 'anti_conflict', 'single_cam', 'optics', 'physics', 'de_ai', 'timeline', 'lock_subject'],
        },
      },
      character_lock: {
        label: '👤 定妆锁脸生图套组',
        mode: 'image',
        params: {
          reasoning_effort: 'medium',
          temperature: 0.55,
          max_tokens: 8192,
          context_turns: 16,
          output_lang: 'zh',
          prompt_detail: 'cinematic',
          target_chars: 0,
          variant_count: 2,
          prompt_style: 'film_realistic',
          prompt_enhancers: ['muse_stability', 'anti_conflict', 'optics', 'physics', 'de_ai', 'lock_subject'],
        },
      },
    };
    const pick = presets[name];
    if (!pick) return;
    const cur = this._getCurrentParams();
    const merged = { ...cur, ...pick.params };
    this.currentSession.params = merged;
    if (pick.mode && $('psModeSel')) {
      $('psModeSel').value = pick.mode;
      this.currentSession.mode = pick.mode;
    }
    await this._commitParams(merged, false);
    await this._persistSessionMeta();
    toast(`✓ 已一键切换并固定「${pick.label}」`, 'ok');
  },

  onDetailSelChange() {
    const val = $('psDetailSel')?.value || 'standard';
    if (val !== 'custom' && $('psTargetCharsInput')) {
      $('psTargetCharsInput').value = '0';
    } else if (val === 'custom' && $('psTargetCharsInput') && Number($('psTargetCharsInput').value || 0) <= 0) {
      $('psTargetCharsInput').value = '400';
    }
    this.saveParams(false);
  },

  setTargetChars(n) {
    const num = Math.max(0, Math.min(12000, Math.round(Number(n) || 0)));
    if ($('psTargetCharsInput')) $('psTargetCharsInput').value = String(num);
    if ($('psDetailSel')) {
      if (num > 0) $('psDetailSel').value = 'custom';
      else if ($('psDetailSel').value === 'custom') $('psDetailSel').value = 'standard';
    }
    this.saveParams(false);
  },

  onTargetCharsInput(rawVal) {
    this.setTargetChars(rawVal);
  },

  toggleEnhancer(key) {
    const cur = this._getCurrentParams();
    const list = new Set(cur.prompt_enhancers || []);
    if (list.has(key)) list.delete(key);
    else list.add(key);
    this._commitParams({ ...cur, prompt_enhancers: Array.from(list) }, false);
  },

  async setEffort(eff) {
    const cur = this._getCurrentParams();
    await this._commitParams({ ...cur, reasoning_effort: eff }, false);
    const map = { auto: '默认', off: '关闭（极速）', low: '低', medium: '中', high: '高（深度推理）' };
    toast(`🧠 模型思考强度已固定为：${map[eff] || eff}`, 'ok');
  },

  async _commitParams(next, showToast = false) {
    this.defaultParams = { ...next };
    if (this._isParamsPinned()) {
      this._savePinnedParams(next);
    }
    if (this.currentSession) {
      this.currentSession.params = { ...next };
    }
    this._syncParamsDom();
    try {
      if (this.currentSession && this.currentSession.id) {
        await api(`/admin/prompt-studio/sessions/${encodeURIComponent(this.currentSession.id)}`, {
          method: 'PUT',
          body: JSON.stringify({ params: next }),
        });
      } else {
        await api('/admin/prompt-studio/default-params', {
          method: 'PUT',
          body: JSON.stringify({ params: next }),
        });
      }
      if (showToast) toast('✓ 导演参数已永久固定并保存生效', 'ok');
    } catch (e) {
      if (showToast) toast('保存参数失败（已本地记住）：' + e.message, 'warn');
    }
  },

  async saveParams(showToast = false) {
    const cur = this._getCurrentParams();
    const targetCharsRaw = Number($('psTargetCharsInput')?.value ?? cur.target_chars);
    const target_chars = targetCharsRaw > 0 ? Math.max(40, Math.min(12000, Math.round(targetCharsRaw))) : 0;
    const activeEnh = Array.from(document.querySelectorAll('#psEnhancerChips button.on')).map(b => b.dataset.enh).filter(Boolean);
    const next = {
      reasoning_effort: cur.reasoning_effort,
      temperature: Number($('psTempRange')?.value ?? cur.temperature),
      output_lang: $('psLangSel')?.value || cur.output_lang,
      prompt_detail: target_chars > 0 ? 'custom' : ($('psDetailSel')?.value || cur.prompt_detail),
      target_chars,
      variant_count: Number($('psVariantSel')?.value ?? cur.variant_count) || 1,
      prompt_style: $('psStyleSel')?.value || cur.prompt_style || 'auto',
      prompt_enhancers: document.querySelectorAll('#psEnhancerChips button').length ? activeEnh : cur.prompt_enhancers,
      max_tokens: Number($('psMaxTokSel')?.value ?? cur.max_tokens),
      context_turns: Number($('psTurnsSel')?.value ?? cur.context_turns),
      custom_system: ($('psCustomSysInput')?.value ?? cur.custom_system).trim(),
    };
    await this._commitParams(next, showToast);
  },

  async resetParams() {
    const def = {
      reasoning_effort: 'auto',
      temperature: 0.7,
      max_tokens: 8192,
      context_turns: 16,
      output_lang: 'zh',
      prompt_detail: 'standard',
      target_chars: 0,
      variant_count: 1,
      prompt_style: 'auto',
      prompt_enhancers: ['anti_conflict', 'muse_stability', 'optics', 'physics', 'de_ai'],
      custom_system: '',
    };
    await this._commitParams(def, true);
  },

  /* ========== 常用提示词收藏夹 & 导出 Markdown & 吸取草稿 ========== */
  _loadFavs() {
    try {
      const raw = JSON.parse(localStorage.getItem(this._favStoreKey) || '[]');
      return Array.isArray(raw) ? raw : [];
    } catch (_) { return []; }
  },

  _saveFavs(list) {
    localStorage.setItem(this._favStoreKey, JSON.stringify(list.slice(0, 60)));
  },

  saveCardToFav(idx) {
    const card = this._lastCardStore[idx];
    if (!card || !card.prompt) return;
    const list = this._loadFavs();
    if (list.some(x => x.prompt === card.prompt)) {
      return toast('这条提示词已经在收藏夹里了', 'warn');
    }
    list.unshift({
      id: 'fav_' + Date.now(),
      title: card.title || '精选提示词',
      kind: card.kind || 'video',
      aspect_ratio: card.aspect_ratio || '',
      duration: card.duration || 0,
      prompt: card.prompt,
      saved_at: Math.floor(Date.now() / 1000),
    });
    this._saveFavs(list);
    if (this.favOpen) this.renderFavorites();
    toast('⭐ 已收藏到精选提示词模板库', 'ok');
  },

  deleteFav(fid) {
    const list = this._loadFavs().filter(x => x.id !== fid);
    this._saveFavs(list);
    this.renderFavorites();
  },

  useFav(fid, mode = 'fill') {
    const item = this._loadFavs().find(x => x.id === fid);
    if (!item) return;
    if (mode === 'chat') {
      const inp = $('psInput');
      if (inp) {
        inp.value = `请参考我收藏的这套高质量模板，帮我基于它二创变体：\n${item.prompt}`;
        inp.focus();
      }
      this.toggleFavPanel();
      return;
    }
    if (typeof Canvas !== 'undefined' && Canvas.applyDirectorPrompt) {
      Canvas.applyDirectorPrompt(item.prompt, item, mode === 'run');
    }
  },

  renderFavorites() {
    const box = $('psFavList');
    if (!box) return;
    const list = this._loadFavs();
    if (!list.length) {
      box.innerHTML = '<div class="hint" style="padding:8px 0">暂无收藏。点击对话中任意提示词卡片上的「⭐ 收藏」即可保存到这里，方便随时跨画布复用或二创。</div>';
      return;
    }
    box.innerHTML = list.map(f => `
      <div class="ps-fav-item">
        <div class="ps-fav-top">
          <span>${f.kind === 'video' ? '🎬' : '🎨'} ${esc(f.title)} <span class="text-muted" style="font-weight:500">${esc(f.aspect_ratio || '')}${f.duration ? ' · ' + f.duration + 's' : ''}</span></span>
          <button type="button" class="ps-tiny-op danger" onclick="PromptStudio.deleteFav(${escJsAttr(f.id)})" title="移除收藏">✕</button>
        </div>
        <div class="ps-fav-text">${esc(f.prompt)}</div>
        <div style="display:flex;gap:5px;flex-wrap:wrap">
          <button type="button" class="ps-pc-btn primary" onclick="PromptStudio.useFav(${escJsAttr(f.id)}, 'run')">⚡ 直接生成</button>
          <button type="button" class="ps-pc-btn" onclick="PromptStudio.useFav(${escJsAttr(f.id)}, 'fill')">📥 填入画布</button>
          <button type="button" class="ps-pc-btn" onclick="PromptStudio.useFav(${escJsAttr(f.id)}, 'chat')">💬 交给导演二创</button>
        </div>
      </div>`).join('');
  },

  pullCanvasDraft() {
    const draft = ($('cvPromptInput')?.value || '').trim();
    if (!draft) return toast('画布底部提示词框目前是空的', 'warn');
    const inp = $('psInput');
    if (inp) {
      inp.value = `这是我画布里的当前提示词草稿，请帮我分析问题并进一步优化：\n\n${draft}`;
      inp.focus();
      toast('✓ 已吸取画布草稿到导演对话框', 'ok');
    }
  },

  exportSessionMarkdown() {
    if (!this.currentSession) return;
    const s = this.currentSession;
    const lines = [`# ${s.title || 'Muse AI 导演提示词对话'}`, ''];
    if (s.style_bible) {
      lines.push('## 创作圣经 / 角色画风锁词', '', s.style_bible, '');
    }
    (s.messages || []).forEach((m, i) => {
      lines.push(`### ${i + 1}. ${m.role === 'user' ? '我' : `AI 导演 (${m.model || 'muse-spark'})`}`, '');
      lines.push(m.content || '', '');
    });
    const blob = new Blob([lines.join('\n')], { type: 'text/markdown;charset=utf-8' });
    const fname = `${(s.title || 'muse-director').replace(/[\\/:*?"<>|]/g, '_')}.md`;
    downloadBlob(blob, fname);
    toast('✓ 已导出当前导演对话为 Markdown', 'ok');
  },

  focusRefineCard(idx) {
    const card = this._lastCardStore[idx];
    if (!card) return;
    const inp = $('psInput');
    if (inp) {
      inp.value = `针对【${card.title || '这张提示词卡片'}】微调一下：`;
      inp.focus();
      inp.setSelectionRange(inp.value.length, inp.value.length);
    }
  },

  toggleCardExpand(el) {
    const body = el?.closest('.ps-prompt-card')?.querySelector('.ps-pc-body');
    if (!body) return;
    const expanded = body.classList.toggle('is-expanded');
    el.textContent = expanded ? '收起' : '展开全文';
  },

  toggleCardInlineEdit(idx, btnEl) {
    const card = this._lastCardStore[idx];
    const cardEl = btnEl?.closest('.ps-prompt-card');
    if (!card || !cardEl) return;
    const bodyEl = cardEl.querySelector('.ps-pc-body');
    const existingTa = cardEl.querySelector('.ps-pc-edit-area');
    if (existingTa) {
      const nextVal = (existingTa.value || '').trim();
      if (nextVal) card.prompt = nextVal;
      existingTa.remove();
      if (bodyEl) {
        bodyEl.textContent = card.prompt;
        bodyEl.hidden = false;
      }
      btnEl.textContent = '✎ 改词';
      const lenEl = cardEl.querySelector('.ps-pc-len');
      if (lenEl) lenEl.textContent = `${card.prompt.length}字`;
      toast('✓ 已更新卡片提示词，可直接点生成或填入画布', 'ok');
      return;
    }
    if (bodyEl) bodyEl.hidden = true;
    const ta = document.createElement('textarea');
    ta.className = 'ps-pc-edit-area';
    ta.value = card.prompt || '';
    ta.oninput = () => { card.prompt = ta.value; };
    bodyEl?.insertAdjacentElement('afterend', ta);
    ta.focus();
    btnEl.textContent = '✓ 完成';
  },

  async regenerateAssistant(assistantMsgId) {
    if (!this.currentSession || this.streaming) return;
    const msgs = this.currentSession.messages || [];
    const idx = msgs.findIndex(m => m.id === assistantMsgId);
    if (idx <= 0) return;
    // 找到紧邻其前的那条用户消息，截断并按当前最新模型/思考强度重发
    let uIdx = idx - 1;
    while (uIdx >= 0 && msgs[uIdx].role !== 'user') uIdx--;
    if (uIdx < 0) return;
    const uMsg = msgs[uIdx];
    try {
      const d = await api(`/admin/prompt-studio/sessions/${encodeURIComponent(this.currentSession.id)}/truncate`, {
        method: 'POST',
        body: JSON.stringify({ message_id: uMsg.id }),
      });
      this.currentSession = d.session;
      this.renderSession();
      await this.sendMessage(uMsg.content || '');
    } catch (e) {
      toast('重新生成失败：' + e.message, 'bad');
    }
  },

  async onBoardChanged(canvasId) {
    if (!this.isOpen || !canvasId) return;
    await this.loadSessions(canvasId);
    await this.resumeSession(canvasId);
  },

  /* ========== 元数据、渠道与会话加载 ========== */
  async loadMeta(force = false) {
    if (this._metaLoaded && !force) return;
    try {
      const d = await api('/admin/prompt-studio/meta');
      this.modes = d.modes || [];
      this.providers = d.providers || [];
      this.defaults = d.defaults || {};
      if (d.default_params && typeof d.default_params === 'object') {
        this.defaultParams = d.default_params;
      }
      this.presets = d.presets || [];
      this._metaLoaded = true;
      this._renderToolbarSelectors();
      this._syncParamsDom();
    } catch (e) {
      toast('加载 AI 导演配置失败：' + e.message, 'bad');
    }
  },

  _renderToolbarSelectors() {
    const modeSel = $('psModeSel');
    if (modeSel && this.modes.length) {
      const curM = this.currentSession?.mode || modeSel.value || 'video';
      modeSel.innerHTML = this.modes.map(m =>
        `<option value="${esc(m.id)}" ${m.id === curM ? 'selected' : ''}>${esc(m.label)}</option>`
      ).join('');
    }
    const provSel = $('psProvSel');
    if (provSel) {
      const curP = this.currentSession?.provider_id || this.defaults.chat_provider_id || 'builtin_muse';
      provSel.innerHTML = this.providers
        .filter(p => p.enabled !== false)
        .map(p => `<option value="${esc(p.id)}" ${p.id === curP ? 'selected' : ''}>${esc(p.name)}</option>`)
        .join('');
    }
    this._syncModelSelector(this.currentSession?.model || this.defaults.chat_model || '');
  },

  _syncModelSelector(preferredModel = '') {
    const provSel = $('psProvSel');
    const modSel = $('psModelSel');
    if (!provSel || !modSel) return;
    const pid = provSel.value || 'builtin_muse';
    const prov = this.providers.find(p => p.id === pid);
    const models = (prov && prov.models && prov.models.length) ? [...prov.models] : ['muse-spark'];
    if (preferredModel && !models.includes(preferredModel)) {
      models.unshift(preferredModel);
    }
    const cur = preferredModel || models[0] || '';
    modSel.innerHTML = models.map(m =>
      `<option value="${esc(m)}" ${m === cur ? 'selected' : ''}>${esc(m)}</option>`
    ).join('');
  },

  async onProviderSelectChange() {
    this._syncModelSelector('');
    await this._persistSessionMeta();
  },

  async onModelOrModeChange() {
    await this._persistSessionMeta();
  },

  async _persistSessionMeta() {
    if (!this.currentSession) return;
    const mode = $('psModeSel')?.value || 'video';
    const provider_id = $('psProvSel')?.value || 'builtin_muse';
    const model = $('psModelSel')?.value || '';
    this.currentSession.mode = mode;
    this.currentSession.provider_id = provider_id;
    this.currentSession.model = model;
    try {
      localStorage.setItem('muse_ps_last_toolbar_v1', JSON.stringify({ mode, provider_id, model }));
    } catch (_) {}
    try {
      await api(`/admin/prompt-studio/sessions/${encodeURIComponent(this.currentSession.id)}`, {
        method: 'PUT',
        body: JSON.stringify({ mode, provider_id, model }),
      });
    } catch (_) {}
  },

  async loadSessions(canvasId = '', query = '') {
    try {
      const qs = new URLSearchParams();
      if (canvasId) qs.set('canvas_id', canvasId);
      if (query) qs.set('q', query);
      const d = await api('/admin/prompt-studio/sessions?' + qs.toString());
      this.sessions = d.sessions || [];
      this.renderSessionList();
    } catch (_) {}
  },

  async resumeSession(canvasId = '') {
    try {
      const qs = canvasId ? `?canvas_id=${encodeURIComponent(canvasId)}` : '';
      const d = await api('/admin/prompt-studio/resume' + qs);
      this.currentSession = d.session;
      this._renderToolbarSelectors();
      this.renderSession();
      this.renderSessionList();
    } catch (e) {
      toast('恢复历史对话失败：' + e.message, 'bad');
    }
  },

  async openSession(sid) {
    try {
      const d = await api(`/admin/prompt-studio/sessions/${encodeURIComponent(sid)}`);
      this.currentSession = d.session;
      this._renderToolbarSelectors();
      this.renderSession();
      this.renderSessionList();
      if (!this.isFullscreen && this.sidebarOpen) this.toggleSidebar();
    } catch (e) {
      toast('打开会话失败：' + e.message, 'bad');
    }
  },

  async createSession() {
    const canvasId = (typeof Canvas !== 'undefined' && Canvas.boardId) ? Canvas.boardId : '';
    let lastTb = {};
    try { lastTb = JSON.parse(localStorage.getItem('muse_ps_last_toolbar_v1') || '{}') || {}; } catch (_) {}
    const mode = $('psModeSel')?.value || lastTb.mode || 'video';
    const provider_id = $('psProvSel')?.value || lastTb.provider_id || this.defaults.chat_provider_id || 'builtin_muse';
    const model = $('psModelSel')?.value || lastTb.model || this.defaults.chat_model || '';
    try {
      const d = await api('/admin/prompt-studio/sessions', {
        method: 'POST',
        body: JSON.stringify({ mode, canvas_id: canvasId, provider_id, model }),
      });
      this.currentSession = d.session;
      await this.loadSessions(canvasId);
      this._renderToolbarSelectors();
      this.renderSession();
      toast('✓ 已新建导演会话（自动永久保存）', 'ok');
    } catch (e) {
      toast('新建会话失败：' + e.message, 'bad');
    }
  },

  async renameSession(sid, ev) {
    if (ev) ev.stopPropagation();
    const s = this.sessions.find(x => x.id === sid);
    const next = await new Promise((resolve) => {
      let done = false;
      const finish = (v) => { if (!done) { done = true; resolve(v); } };
      openModal({
        title: '重命名导演会话',
        body: `
          <div class="form-group">
            <label>新会话标题</label>
            <input type="text" id="psRenameInput" value="${esc(s?.title || '')}" placeholder="输入会话名称" autocomplete="off">
          </div>`,
        footer: `
          <button type="button" class="btn-ghost" data-no>取消</button>
          <button type="button" class="btn-primary" data-yes>保存</button>`,
        onMount(ov, closeFn) {
          const inp = ov.querySelector('#psRenameInput');
          const submit = () => { finish((inp.value || '').trim() || null); closeFn(); };
          ov.querySelector('[data-no]').onclick = () => { finish(null); closeFn(); };
          ov.querySelector('[data-yes]').onclick = submit;
          inp.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); submit(); } };
          setTimeout(() => { inp.focus(); inp.select(); }, 30);
        },
        onClose() { finish(null); },
      });
    });
    if (!next) return;
    try {
      const d = await api(`/admin/prompt-studio/sessions/${encodeURIComponent(sid)}`, {
        method: 'PUT',
        body: JSON.stringify({ title: next }),
      });
      if (this.currentSession && this.currentSession.id === sid) {
        this.currentSession.title = d.session.title;
        this._syncHeaderTitle();
      }
      await this.loadSessions((typeof Canvas !== 'undefined' && Canvas.boardId) || '');
      toast('✓ 会话已重命名', 'ok');
    } catch (e) {
      toast('重命名失败：' + e.message, 'bad');
    }
  },

  async togglePin(sid, ev) {
    if (ev) ev.stopPropagation();
    const s = this.sessions.find(x => x.id === sid);
    if (!s) return;
    try {
      await api(`/admin/prompt-studio/sessions/${encodeURIComponent(sid)}`, {
        method: 'PUT',
        body: JSON.stringify({ pinned: !s.pinned }),
      });
      await this.loadSessions((typeof Canvas !== 'undefined' && Canvas.boardId) || '');
    } catch (e) {
      toast('操作失败：' + e.message, 'bad');
    }
  },

  async deleteSession(sid, ev) {
    if (ev) ev.stopPropagation();
    const ok = await confirmDialog('确认永久删除该条导演对话记录吗？删除后无法恢复。', { title: '删除对话', danger: true });
    if (!ok) return;
    try {
      await api(`/admin/prompt-studio/sessions/${encodeURIComponent(sid)}`, { method: 'DELETE' });
      const cid = (typeof Canvas !== 'undefined' && Canvas.boardId) || '';
      await this.loadSessions(cid);
      if (this.currentSession && this.currentSession.id === sid) {
        await this.resumeSession(cid);
      }
      toast('已删除会话', 'ok');
    } catch (e) {
      toast('删除失败：' + e.message, 'bad');
    }
  },

  renderSessionList() {
    const box = $('psSessionList');
    if (!box) return;
    const curId = this.currentSession?.id || '';
    const curBoard = (typeof Canvas !== 'undefined' && Canvas.boardId) || '';
    if (!this.sessions.length) {
      box.innerHTML = '<div class="hint" style="padding:12px;text-align:center">暂无历史对话</div>';
      return;
    }
    box.innerHTML = this.sessions.map(s => {
      const bindTag = (curBoard && s.canvas_id === curBoard) ? '🎨 ' : '';
      const pinTag = s.pinned ? '📌 ' : '';
      return `
        <div class="ps-session-item ${s.id === curId ? 'active' : ''}" onclick="PromptStudio.openSession(${escJsAttr(s.id)})">
          <div class="ps-session-top">
            <span class="ps-session-name" title="${esc(s.title)}">${pinTag}${bindTag}${esc(s.title)}</span>
            <span class="ps-session-ops">
              <button type="button" class="ps-tiny-op" onclick="PromptStudio.togglePin(${escJsAttr(s.id)}, event)" title="置顶/取消置顶">📌</button>
              <button type="button" class="ps-tiny-op" onclick="PromptStudio.renameSession(${escJsAttr(s.id)}, event)" title="重命名">✎</button>
              <button type="button" class="ps-tiny-op danger" onclick="PromptStudio.deleteSession(${escJsAttr(s.id)}, event)" title="删除">✕</button>
            </span>
          </div>
          <div class="ps-session-meta">${s.message_count || 0} 条 · ${esc(s.model || 'muse-spark')}${s.has_memory ? ' · 🧠有记忆' : ''}</div>
        </div>`;
    }).join('');
  },

  _syncHeaderTitle() {
    const tEl = $('psSessionTitle');
    const sEl = $('psSessionSub');
    if (tEl) tEl.textContent = this.currentSession?.title || 'AI 导演提示词工坊';
    if (sEl) {
      const cnt = (this.currentSession?.messages || []).length;
      sEl.textContent = cnt
        ? `已永久保存 ${cnt} 条对话 · 打开自动续接`
        : '支持外部多模型对话共创 · 电影级六维优化 · 永久记忆';
    }
  },

  renderSession() {
    this._syncHeaderTitle();
    this._syncParamsDom();
    this.syncCanvasContextBanner();
    const bibleEl = $('psStyleBibleInput');
    if (bibleEl) bibleEl.value = this.currentSession?.style_bible || '';
    const sumEl = $('psMemorySummaryBox');
    if (sumEl) {
      const mem = (this.currentSession?.memory_summary || '').trim();
      sumEl.textContent = mem || '（对话超过 22 条后将自动提炼滚动长期记忆，也可点击右上角「提炼记忆」立即归档）';
    }
    this.renderMessages();
    this.renderAttachedImages();
  },

  renderMessages() {
    const box = $('psMessages');
    if (!box) return;
    this._lastCardStore = [];
    const msgs = this.currentSession?.messages || [];
    if (!msgs.length) {
      box.innerHTML = `
        <div class="ps-welcome">
          <h4>🎬 欢迎使用 AI 导演提示词工坊</h4>
          <div>这里可以自由接入 <b>DeepSeek / OpenAI / Claude / Gemini / 中转站 / 本地 Ollama</b>，与你多轮讨论打磨出真正高质感、零参数冲突的电影视频与生图提示词。所有对话永久保存，下次打开自动续接。</div>
          <div class="ps-starter-chips">
            <button type="button" class="ps-starter-chip" onclick="PromptStudio.sendQuick('帮我设计一段10秒电影级雨夜赛博东京街头镜头，主角是一位穿风衣的东亚年轻女性，重点突出缓慢推进运镜和霓虹水洼光影')">🌃 电影雨夜运镜</button>
            <button type="button" class="ps-starter-chip" onclick="PromptStudio.sendQuick('帮我拆解一组 4 个连贯镜头的高级商业产品广告分镜，主角是一款磨砂钛金属无线耳机，必须锁死光影和风格一致')">🎞 4 镜头连贯分镜</button>
            <button type="button" class="ps-starter-chip" onclick="PromptStudio.sendQuick('把我画布当前输入框里的草稿彻底优化成电影级零冲突提示词，并指出原词问题')">✨ 诊断画布草稿</button>
            <button type="button" class="ps-starter-chip" onclick="PromptStudio.attachSelectedCanvasImages(true)">👁 看图反推提示词</button>
          </div>
        </div>`;
      return;
    }

    box.innerHTML = msgs.map(m => this._renderOneMessageHtml(m)).join('');
    box.scrollTop = box.scrollHeight;
  },

  _renderOneMessageHtml(m) {
    const isUser = m.role === 'user';
    const cards = Array.isArray(m.prompt_cards) ? m.prompt_cards : [];
    const displayText = isUser ? (m.content || '') : this._stripPromptBlocksForProse(m.content || '', cards.length > 0);

    const imgsHtml = (m.images && m.images.length)
      ? `<div class="ps-msg-imgs">${m.images.map(fn => `<img src="/v1/media/${encodeURIComponent(fn)}" alt="">`).join('')}</div>`
      : '';

    const reasonHtml = (!isUser && m.reasoning)
      ? `<details class="ps-reasoning"><summary>🧠 思考过程（已自动与提示词正文隔离）</summary><div class="ps-reasoning-body">${esc(m.reasoning)}</div></details>`
      : '';

    let cardsHtml = '';
    if (!isUser && cards.length) {
      const startIdx = this._lastCardStore.length;
      cards.forEach(c => this._lastCardStore.push(c));
      cardsHtml = cards.map((c, offset) => {
        const gIdx = startIdx + offset;
        const kLabel = c.kind === 'video' ? '🎬 视频' : '🎨 生图';
        const metaPrefix = [
          c.aspect_ratio || '',
          c.kind === 'video' && c.duration ? `${c.duration}s` : '',
        ].filter(Boolean).join(' · ');
        const isLong = (c.prompt || '').length > 260;
        const isVidParentSelected = (typeof Canvas !== 'undefined' && Canvas.getSelectedReadyNodes)
          ? Canvas.getSelectedReadyNodes().some(n => n.kind === 'video')
          : false;
        const runBtnLabel = (c.kind === 'video' && isVidParentSelected) ? '⏭ 续接视频生成' : '⚡ 直接生成';
        const curTc = Number(this._getCurrentParams().target_chars || 0);
        const lenTxt = curTc > 0 ? `${(c.prompt || '').length}/${curTc}字` : `${(c.prompt || '').length}字`;
        return `
          <div class="ps-prompt-card">
            <div class="ps-pc-head">
              <span>${kLabel} · ${esc(c.title || '成品提示词')}</span>
              <span class="ps-pc-tags">
                <span>${esc(metaPrefix)}${metaPrefix ? ' · ' : ''}<span class="ps-pc-len ${curTc > 0 ? 'is-target' : ''}">${lenTxt}</span></span>
                ${isLong ? `<button type="button" class="ps-tiny-op" onclick="PromptStudio.toggleCardExpand(this)" style="margin-left:4px">展开全文</button>` : ''}
              </span>
            </div>
            <div class="ps-pc-body">${esc(c.prompt)}</div>
            <div class="ps-pc-actions">
              <button type="button" class="ps-pc-btn primary ps-card-run-btn" data-card-kind="${esc(c.kind)}" onclick="PromptStudio.useCard(${gIdx}, true)">${runBtnLabel}</button>
              <button type="button" class="ps-pc-btn" onclick="PromptStudio.useCard(${gIdx}, false)">📥 填入</button>
              <button type="button" class="ps-pc-btn" onclick="PromptStudio.toggleCardInlineEdit(${gIdx}, this)" title="直接在卡片内微调个别字词后即可直接出片">✎ 改词</button>
              <button type="button" class="ps-pc-btn" onclick="PromptStudio.focusRefineCard(${gIdx})">🎯 追改</button>
              <button type="button" class="ps-pc-btn" onclick="PromptStudio.quickAdjustCard(${gIdx}, 'expand')" title="保留核心主体，把这条提示词扩写得更丰富精准">➕ 扩细</button>
              <button type="button" class="ps-pc-btn" onclick="PromptStudio.quickAdjustCard(${gIdx}, 'shrink')" title="精简压缩、去冲突，让 Muse 一次稳出片">✂️ 缩稳</button>
              <button type="button" class="ps-pc-btn" onclick="PromptStudio.appendCardToBible(${gIdx})" title="把这张卡片的角色与画风设定锁定进创作圣经，跨镜头永久防换脸">🔒 锁圣经</button>
              <button type="button" class="ps-pc-btn" onclick="PromptStudio.saveCardToFav(${gIdx})">⭐ 收藏</button>
              <button type="button" class="ps-pc-btn" onclick="PromptStudio.cardToNote(${gIdx})">📝 便签</button>
              <button type="button" class="ps-pc-btn" onclick="PromptStudio.copyCard(${gIdx})">📋 复制</button>
            </div>
          </div>`;
      }).join('');
      if (cards.length >= 2) {
        const vidCards = cards.filter(c => c.kind === 'video');
        const estSec = vidCards.reduce((acc, c) => acc + (Number(c.duration) || 10), 0);
        const serialBtn = vidCards.length >= 2
          ? `<button type="button" class="ps-pc-btn serial-star" onclick="PromptStudio.runSerialStoryboard(${startIdx}, ${cards.length})" title="按顺序自动拍完每一镜、自动抽尾帧无缝续拍，全部完成后自动离线拼成 ${estSec} 秒完整长片！">▶ 一键串行连拍并合片（${vidCards.length}镜 · ~${estSec}s）</button>`
          : '';
        cardsHtml += `
          <div class="ps-batch-bar">
            ${serialBtn}
            <button type="button" class="ps-pc-btn primary" onclick="PromptStudio.sendCardsBatch(${startIdx}, ${cards.length}, true)">🚀 并行批量抽卡 (${cards.length})</button>
            <button type="button" class="ps-pc-btn" onclick="PromptStudio.sendCardsBatch(${startIdx}, ${cards.length}, false)">📝 存为画布便签</button>
          </div>`;
      }
    }

    const effLabels = { off: '⚡无思考', low: '🧠低思考', medium: '🧠中思考', high: '🔥高思考' };
    const effTag = (!isUser && m.reasoning_effort && effLabels[m.reasoning_effort])
      ? `<span class="ps-meta-pill">${effLabels[m.reasoning_effort]}</span>`
      : '';
    const latTag = (!isUser && m.latency_ms > 0)
      ? `<span class="ps-meta-pill">${(m.latency_ms / 1000).toFixed(1)}s</span>`
      : '';
    const metaTxt = isUser
      ? `我`
      : `AI 导演 · ${esc(m.model || 'muse-spark')}`;
    const isRealId = Boolean(m.id && m.id !== 'tmp_u');
    const opsHtml = isUser
      ? (isRealId ? `<button type="button" class="ps-tiny-op" onclick="PromptStudio.editAndResend(${escJsAttr(m.id)})" title="从此条修改并重新生成">↺ 重问</button>` : '')
      : (isRealId ? `
          <button type="button" class="ps-tiny-op" onclick="PromptStudio.regenerateAssistant(${escJsAttr(m.id)})" title="用当前最新模型与思考强度重新生成本条回答">↺ 重答</button>
          <button type="button" class="ps-tiny-op" onclick="PromptStudio.copyMessageText(${escJsAttr(m.id)})" title="复制本条回复全文">📋 复制</button>` : '');

    return `
      <div class="ps-msg ${isUser ? 'user' : 'assistant'}" data-mid="${esc(m.id || '')}">
        <div class="ps-msg-meta">
          <span>${metaTxt}</span>
          ${effTag}${latTag}
          ${opsHtml}
        </div>
        ${imgsHtml}
        ${reasonHtml}
        ${displayText ? `<div class="ps-msg-bubble">${isUser ? esc(displayText) : this._formatProseHtml(displayText)}</div>` : ''}
        ${cardsHtml}
      </div>`;
  },

  _formatProseHtml(text) {
    // 严格先 HTML 转义再做轻量安全排版（加粗、行内代码），杜绝 XSS
    return esc(text || '')
      .replace(/\*\*([^*]+)\*\*/g, '<b>$1</b>')
      .replace(/`([^`\n]+)`/g, '<code>$1</code>');
  },

  copyMessageText(messageId) {
    const m = (this.currentSession?.messages || []).find(x => x.id === messageId);
    if (!m || !m.content) return;
    if (typeof Accounts !== 'undefined' && Accounts.copyText) {
      Accounts.copyText(m.content, '回复内容已复制');
    } else if (navigator.clipboard) {
      navigator.clipboard.writeText(m.content).then(() => toast('✓ 已复制', 'ok'));
    }
  },

  _stripPromptBlocksForProse(text, hasCards) {
    if (!hasCards) return text;
    return String(text || '')
      .replace(/<<<PROMPT\b[^>]*>>>[\s\S]*?<<<END_PROMPT>>>/gi, '')
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  },

  /* ========== 画布联动：挂参考图、填词、直接出片、批量分镜、节点纠错 ========== */
  attachSelectedCanvasImages(autoAskVision = false) {
    if (typeof Canvas === 'undefined' || !Canvas.getSelectedReadyNodes) {
      return toast('请先在画布中选中至少一张图片节点', 'warn');
    }
    const imgs = Canvas.getSelectedReadyNodes().filter(n => n.kind === 'image' && n.filename);
    if (!imgs.length) {
      return toast('请先点击选中画布里的图片节点（按住 Shift 可多选）', 'warn');
    }
    imgs.slice(0, 4).forEach(n => {
      if (!this.attachedImages.some(x => x.filename === n.filename)) {
        this.attachedImages.push({
          filename: n.filename,
          url: n.url || ('/v1/media/' + encodeURIComponent(n.filename)),
          label: (n.prompt || n.filename).slice(0, 18),
        });
      }
    });
    this.attachedImages = this.attachedImages.slice(0, 4);
    this.renderAttachedImages();
    toast(`✓ 已挂载 ${this.attachedImages.length} 张画布参考图给 AI 导演`, 'ok');
    if (autoAskVision) {
      const modeSel = $('psModeSel');
      if (modeSel) modeSel.value = 'vision_fix';
      this.sendMessage('请仔细观察我挂载的这张画布图片，反推一份高还原度、可直接用于生成的电影级结构化提示词；如果画面有穿帮或瑕疵也请指出并修复。');
    }
  },

  removeAttachedImage(idx) {
    this.attachedImages.splice(idx, 1);
    this.renderAttachedImages();
  },

  renderAttachedImages() {
    const strip = $('psAttachStrip');
    if (!strip) return;
    if (!this.attachedImages.length) {
      strip.hidden = true;
      strip.innerHTML = '';
      return;
    }
    strip.hidden = false;
    strip.innerHTML = this.attachedImages.map((it, idx) => `
      <span class="ps-attach-chip">
        <img src="${esc(it.url)}" alt="">
        <span>${esc(it.label)}</span>
        <button type="button" class="ps-tiny-op danger" onclick="PromptStudio.removeAttachedImage(${idx})">×</button>
      </span>`).join('');
  },

  useCard(idx, autoRun = false) {
    const card = this._lastCardStore[idx];
    if (!card) return;
    if (typeof Canvas !== 'undefined' && Canvas.applyDirectorPrompt) {
      Canvas.applyDirectorPrompt(card.prompt, card, autoRun);
      if (autoRun && this.isFullscreen) this.toggleFullscreen();
    } else {
      this.copyCard(idx);
    }
  },

  cardToNote(idx) {
    const card = this._lastCardStore[idx];
    if (!card || typeof Canvas === 'undefined' || !Canvas.addNoteNode) return;
    Canvas.addNoteNode(`【${card.title || '分镜提示词'}】\n${card.prompt}`);
    toast('✓ 已作为便签卡添加到画布', 'ok');
  },

  quickAdjustCard(idx, action) {
    const card = this._lastCardStore[idx];
    if (!card || !card.prompt) return;
    const title = card.title || '该提示词卡片';
    if (action === 'expand') {
      this.sendMessage(`请基于卡片「${title}」，严格保留原主角身份块与单一运镜方向，将画面细节、三点布光、材质物理微动态与音画同步层大幅扩写丰富（更精准、更有电影质感），输出新版卡片：\n\n${card.prompt}`);
    } else {
      this.sendMessage(`请基于卡片「${title}」，把内容精简压缩至更稳妥的篇幅（约 120~180 字），彻底剔除冗余或可能引发冲突的修饰，保留核心身份锁词与单一主运镜，确保 Muse 一次稳定出片：\n\n${card.prompt}`);
    }
  },

  async appendCardToBible(idx) {
    const card = this._lastCardStore[idx];
    if (!card || !card.prompt || !this.currentSession) return;
    const prev = (this.currentSession.style_bible || '').trim();
    const snippet = `【${card.title || '锁定设定'}】${card.prompt.slice(0, 600)}`;
    const nextBible = prev ? `${prev}\n\n${snippet}` : snippet;
    this.currentSession.style_bible = nextBible.slice(0, 12000);
    if ($('psStyleBibleInput')) $('psStyleBibleInput').value = this.currentSession.style_bible;
    try {
      await api(`/admin/prompt-studio/sessions/${encodeURIComponent(this.currentSession.id)}`, {
        method: 'PUT',
        body: JSON.stringify({ style_bible: this.currentSession.style_bible }),
      });
      toast('🔒 已将该卡核心设定追加锁定到「创作圣经」（后续每轮自动携带防换脸）', 'ok');
    } catch (e) {
      toast('写入创作圣经失败：' + e.message, 'bad');
    }
  },

  copyCard(idx) {
    const card = this._lastCardStore[idx];
    if (!card) return;
    if (typeof Accounts !== 'undefined' && Accounts.copyText) {
      Accounts.copyText(card.prompt, '提示词已复制');
    } else if (navigator.clipboard) {
      navigator.clipboard.writeText(card.prompt).then(() => toast('✓ 提示词已复制', 'ok'));
    }
  },

  async sendCardsBatch(startIdx, count, autoRun = false) {
    const cards = this._lastCardStore.slice(startIdx, startIdx + count);
    if (!cards.length || typeof Canvas === 'undefined' || !Canvas.importDirectorStoryboard) return;
    await Canvas.importDirectorStoryboard(cards, autoRun);
    if (this.isFullscreen) this.toggleFullscreen();
  },

  async runSerialStoryboard(startIdx, count) {
    const cards = this._lastCardStore.slice(startIdx, startIdx + count).filter(c => c.kind === 'video');
    if (cards.length < 2 || typeof Canvas === 'undefined' || !Canvas.startSerialStoryboard) {
      return toast('至少需要 2 个视频分镜卡片才能启动串行自动连拍', 'warn');
    }
    if (this.isFullscreen) this.toggleFullscreen();
    await Canvas.startSerialStoryboard(cards);
  },

  async openForVideoBreakdown(videoNode, frames = [], durationSec = 0) {
    if (!videoNode || !frames.length) return;
    await this.open();
    if ($('psModeSel')) {
      $('psModeSel').value = 'video_breakdown';
      await this._persistSessionMeta();
    }
    this.attachedImages = frames.slice(0, 6).map((f, i) => ({
      filename: f.filename,
      url: f.url || ('/v1/media/' + encodeURIComponent(f.filename)),
      label: `关键帧${i + 1} (${Number(f.sec || 0).toFixed(1)}s)`,
    }));
    this.renderAttachedImages();
    const durTxt = durationSec > 0 ? `${Number(durationSec).toFixed(1)} 秒` : '原视频';
    const msg = `我刚对一段参考视频（时长约 ${durTxt}，画幅 ${videoNode.aspectRatio || '16:9'}）按时间顺序抽取了 ${this.attachedImages.length} 张关键帧。\n请帮我做专业拉片拆解：\n1）提炼原片的画风、色调、布光配方与固定角色锁词表；\n2）拆解为 ${Math.max(3, Math.min(6, this.attachedImages.length))} 个首尾严密衔接、每个 10 秒的独立分镜提示词卡片（<<<PROMPT ...>>>），确保我可以直接一键串行连拍复刻成完整长片！`;
    await this.sendMessage(msg);
  },

  async openWithNodeFix(node, parentNode = null, lastFrameInfo = null) {
    if (!node) return;
    await this.open();
    const isExtend = Boolean(parentNode && parentNode.kind === 'video');
    if (isExtend && $('psModeSel')) {
      $('psModeSel').value = 'i2v_extend';
      await this._persistSessionMeta();
    }
    if (lastFrameInfo && lastFrameInfo.filename) {
      this.attachedImages = [{
        filename: lastFrameInfo.filename,
        url: lastFrameInfo.url || ('/v1/media/' + encodeURIComponent(lastFrameInfo.filename)),
        label: '上一视频尾帧',
      }];
      this.renderAttachedImages();
    }
    const errTxt = node.museReply || node.error || '生成失败';
    const parentSection = isExtend
      ? `\n\n【重要：这是基于上一个视频的「尾帧无缝续拍」任务，我已重新选中该父视频并挂载其尾帧画面】\n上一视频原提示词：${(parentNode.prompt || '').slice(0, 2000)}\n请务必按图生视频/尾帧续拍规范撰写，承接尾帧的人物外貌、服装、场景与光影，不要重写成无关联的纯文生提示词！`
      : '';
    const msg = `我刚刚在 Muse 画布里提交了下面这段${node.kind === 'video' ? '视频' : '图片'}提示词（目标画幅：${node.aspectRatio || '默认'}，时长：${node.duration || 5}秒），但任务失败/被拦截：\n\n【Muse 反馈】\n${errTxt.slice(0, 1200)}\n\n【我的原始提示词】\n${(node.prompt || '').slice(0, 8000)}${parentSection}\n\n请帮我消除所有冲突和歧义，重写一份可直接一次成功出片的高质感提示词卡片！`;
    await this.sendMessage(msg);
  },

  async openForVideoContinue(videoNode, frameInfo = null) {
    if (!videoNode) return;
    await this.open();
    if ($('psModeSel')) {
      $('psModeSel').value = 'i2v_extend';
      await this._persistSessionMeta();
    }
    if (frameInfo && frameInfo.filename) {
      this.attachedImages = [{
        filename: frameInfo.filename,
        url: frameInfo.url || ('/v1/media/' + encodeURIComponent(frameInfo.filename)),
        label: '上一视频尾帧',
      }];
      this.renderAttachedImages();
    }
    const inp = $('psInput');
    if (inp) {
      inp.value = `这是我上一段已生成视频的尾帧（画幅 ${videoNode.aspectRatio || '16:9'}，原镜头内容：${(videoNode.prompt || '').slice(0, 240)}）。\n请帮我设计下一段 ${videoNode.duration || 10} 秒的无缝续拍提示词，严格延续人物长相、服装、场景与光影，让动作和运镜自然推进下去：`;
      inp.focus();
      inp.setSelectionRange(inp.value.length, inp.value.length);
    }
    toast('✓ 已切至「尾帧续拍模式」并挂载上一视频尾帧，直接补充你的剧情想法或按 Enter 生成续拍词', 'ok');
  },

  /* ========== 流式多轮对话发送 ========== */
  sendQuick(text) {
    const inp = $('psInput');
    if (inp) inp.value = text;
    this.sendMessage(text);
  },

  async editAndResend(messageId) {
    if (!this.currentSession || this.streaming) return;
    const msg = (this.currentSession.messages || []).find(m => m.id === messageId);
    if (!msg) return;
    try {
      const d = await api(`/admin/prompt-studio/sessions/${encodeURIComponent(this.currentSession.id)}/truncate`, {
        method: 'POST',
        body: JSON.stringify({ message_id: messageId }),
      });
      this.currentSession = d.session;
      this.renderSession();
      const inp = $('psInput');
      if (inp) {
        inp.value = msg.content || '';
        inp.focus();
      }
      toast('已回退到该条提问，修改后按 Enter 重发', 'ok');
    } catch (e) {
      toast('回退失败：' + e.message, 'bad');
    }
  },

  stopStream() {
    if (this._abortCtrl) {
      this._abortCtrl.abort();
      this._abortCtrl = null;
    }
  },

  async sendMessage(overrideText = null) {
    if (this.streaming) return;
    const inp = $('psInput');
    const text = (overrideText !== null ? String(overrideText) : (inp?.value || '')).trim();
    if (!text) return toast('请先输入你的画面想法或修改要求', 'warn');

    const canvasId = (typeof Canvas !== 'undefined' && Canvas.boardId) ? Canvas.boardId : '';
    if (!this.currentSession) {
      await this.resumeSession(canvasId);
    }
    if (!this.currentSession) return;

    if (inp) inp.value = '';
    this.streaming = true;
    this._syncSendBtn(true);

    const mode = $('psModeSel')?.value || this.currentSession.mode || 'video';
    const provider_id = $('psProvSel')?.value || this.currentSession.provider_id || 'builtin_muse';
    const model = $('psModelSel')?.value || this.currentSession.model || '';
    const images = this.attachedImages.map(x => x.filename);
    const canvasCtx = (typeof Canvas !== 'undefined' && Canvas.getDirectorContext) ? Canvas.getDirectorContext() : {};

    // 先在界面上渲染用户消息与流式占位气泡
    const box = $('psMessages');
    if (box) {
      if (!(this.currentSession.messages || []).length) box.innerHTML = '';
      box.insertAdjacentHTML('beforeend', this._renderOneMessageHtml({
        id: 'tmp_u',
        role: 'user',
        content: text,
        images,
      }));
      box.insertAdjacentHTML('beforeend', `
        <div class="ps-msg assistant" id="psLiveMsg">
          <div class="ps-msg-meta"><span>AI 导演 · ${esc(model || 'muse-spark')}</span><span id="psLiveStatus">思考中…</span></div>
          <details class="ps-reasoning" id="psLiveReasonWrap" hidden><summary>🧠 实时思考过程…</summary><div class="ps-reasoning-body" id="psLiveReasonBody"></div></details>
          <div class="ps-msg-bubble" id="psLiveBubble">…</div>
        </div>`);
      box.scrollTop = box.scrollHeight;
    }

    this._abortCtrl = new AbortController();
    const originSid = this.currentSession.id;
    let accContent = '';
    let accReason = '';
    let serverSavedUser = false;
    let receivedDone = false;

    try {
      const headers = { 'Content-Type': 'application/json' };
      const authKey = (typeof State !== 'undefined' && State.key) || localStorage.getItem('muse_hub_key') || '';
      if (authKey) headers['Authorization'] = 'Bearer ' + authKey;

      const resp = await fetch(`/admin/prompt-studio/sessions/${encodeURIComponent(originSid)}/chat`, {
        method: 'POST',
        headers,
        body: JSON.stringify({
          message: text,
          mode,
          provider_id,
          model,
          images,
          params: this._getCurrentParams(),
          canvas_context: canvasCtx,
        }),
        signal: this._abortCtrl.signal,
      });

      if (resp.status === 401) {
        if (typeof State !== 'undefined') State.authOK = false;
        throw new Error('管理密钥鉴权失效（HTTP 401），请刷新页面或重新输入管理密钥');
      }
      if (!resp.ok) {
        let errMsg = `HTTP ${resp.status}`;
        try { const j = await resp.json(); errMsg = j.detail || j.error || errMsg; } catch (_) {}
        throw new Error(errMsg);
      }

      this.attachedImages = [];
      this.renderAttachedImages();

      const isSameSession = () => Boolean(this.currentSession && this.currentSession.id === originSid);

      const processBlock = async (block) => {
        const lines = block.split('\n');
        let evName = 'message';
        const dataLines = [];
        for (const ln of lines) {
          if (ln.startsWith('event:')) evName = ln.slice(6).trim();
          else if (ln.startsWith('data:')) dataLines.push(ln.slice(5).trim());
        }
        const dataStr = dataLines.join('\n');
        if (!dataStr) return;
        let payload = {};
        try { payload = JSON.parse(dataStr); } catch (_) { return; }

        if (evName === 'meta' && payload.user_message) {
          serverSavedUser = true;
          if (!isSameSession()) return;
          this.currentSession.messages = this.currentSession.messages || [];
          this.currentSession.messages.push(payload.user_message);
          const tmpEl = box?.querySelector('.ps-msg.user[data-mid="tmp_u"]');
          if (tmpEl) tmpEl.setAttribute('data-mid', payload.user_message.id);
        } else if (evName === 'reasoning') {
          accReason += payload.text || '';
          if (!isSameSession()) return;
          const rw = $('psLiveReasonWrap');
          const rb = $('psLiveReasonBody');
          if (rw) rw.hidden = false;
          if (rb) rb.textContent = accReason;
          this._scrollMessagesToBottom(false);
        } else if (evName === 'delta') {
          accContent += payload.text || '';
          if (!isSameSession()) return;
          const lb = $('psLiveBubble');
          const ls = $('psLiveStatus');
          if (ls) ls.textContent = '生成中…';
          if (lb) lb.textContent = accContent;
          this._scrollMessagesToBottom(false);
        } else if (evName === 'done') {
          receivedDone = true;
          if (isSameSession()) {
            if (payload.message) {
              this.currentSession.messages = this.currentSession.messages || [];
              this.currentSession.messages.push(payload.message);
            }
            if (payload.session_title) this.currentSession.title = payload.session_title;
            this.renderSession();
          }
          await this.loadSessions(canvasId);
        } else if (evName === 'error') {
          throw new Error(payload.error || '上游模型返回错误');
        }
      };

      const reader = resp.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buf = '';

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n');
        const parts = buf.split('\n\n');
        buf = parts.pop() || '';
        for (const block of parts) {
          await processBlock(block);
        }
      }
      if (buf.trim()) {
        await processBlock(buf.trim());
      }
      // 兜底：若流已正常关闭但 done 事件缺失，向服务端拉取最新落盘会话并渲染卡片
      if (!receivedDone && isSameSession()) {
        const d = await api(`/admin/prompt-studio/sessions/${encodeURIComponent(originSid)}`);
        if (isSameSession()) {
          this.currentSession = d.session;
          this.renderSession();
        }
        await this.loadSessions(canvasId);
      }
    } catch (e) {
      if (e.name === 'AbortError') {
        toast('已停止本次回复', 'warn');
        if (this.currentSession && this.currentSession.id === originSid) {
          try {
            const d = await api(`/admin/prompt-studio/sessions/${encodeURIComponent(originSid)}`);
            if (this.currentSession && this.currentSession.id === originSid) {
              this.currentSession = d.session;
              this.renderSession();
            }
          } catch (_) {}
        }
      } else {
        toast('对话失败：' + e.message, 'bad');
        if (!serverSavedUser && inp && !inp.value) {
          inp.value = text;
        }
        const ls = $('psLiveStatus');
        if (ls) ls.textContent = '请求失败';
        const lb = $('psLiveBubble');
        if (lb) {
          lb.innerHTML = `
            <div style="color:#dc2626">⚠️ 请求失败：${esc(e.message)}</div>
            <div style="display:flex;gap:6px;margin-top:8px;flex-wrap:wrap">
              <button type="button" class="ps-pc-btn primary" onclick="PromptStudio.retryLastFailed(${escJsAttr(text)}, ${serverSavedUser ? 'true' : 'false'})">↻ 重新发送</button>
              <button type="button" class="ps-pc-btn" onclick="PromptStudio.openProvidersQuickModal()">⚙ 检查外部 API 配置</button>
            </div>`;
        }
      }
    } finally {
      this.streaming = false;
      this._abortCtrl = null;
      this._syncSendBtn(false);
    }
  },

  async retryLastFailed(text, serverSavedUser = false) {
    if (this.streaming || !this.currentSession) return;
    if (serverSavedUser && (this.currentSession.messages || []).length) {
      const last = this.currentSession.messages[this.currentSession.messages.length - 1];
      if (last && last.role === 'user' && last.id) {
        try {
          const d = await api(`/admin/prompt-studio/sessions/${encodeURIComponent(this.currentSession.id)}/truncate`, {
            method: 'POST',
            body: JSON.stringify({ message_id: last.id }),
          });
          this.currentSession = d.session;
          this.renderSession();
        } catch (_) {}
      }
    } else {
      this.renderSession();
    }
    await this.sendMessage(text);
  },

  _syncSendBtn(running) {
    const sendBtn = $('psSendBtn');
    const stopBtn = $('psStopBtn');
    if (sendBtn) sendBtn.hidden = running;
    if (stopBtn) stopBtn.hidden = !running;
  }
};
