/* ============================================
   Muse Canvas Studio · 任务生成、轮询、续接、节点快捷动作与 AI 导演联动 (canvas_actions.js)
   ============================================ */

Object.assign(Canvas, {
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
      kind === 'video' && parents.length === 1 && parents[0].kind === 'video'
        ? this.vidEditMode
        : (kind === 'video' && parents.length >= 2 && parents.every(p => p.kind === 'image') && this.img2vidMode === 'start_end_frame'
          ? 'start_end_frame'
          : 'auto')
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

      parents.forEach((p, pIdx) => {
        let eKind = 'edit';
        let eLabel = '改图';
        if (editMode === 'start_end_frame') {
          eKind = 'i2v';
          eLabel = pIdx === 0 ? '首帧' : (pIdx === 1 ? '尾帧' : '锚点');
        } else if (parents.length > 1) { eKind = 'edit'; eLabel = '多素材融合'; }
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
      // 自动附带已启用的 📌 角色/场景视觉锚点参考图（自动去重，不覆盖主父视频/首帧位置）
      let anchorAdded = 0;
      if (this.autoAttachAnchors) {
        const anchors = this.getAnchorNodes();
        anchors.forEach(a => {
          const ref = `media://${a.filename}`;
          if (!images.includes(ref) && images.length < 4) {
            images.push(ref);
            anchorAdded += 1;
          }
        });
      }

      // 同对话线程继承：优先延续节点本身绑定的 Muse 对话链接，否则在单父节点续拍/改图时自动沿用父节点所在的 Muse 对话线程
      let useMuseUrl = node.museThreadUrl || '';
      let useMuseAcc = node.museAccountId || '';
      if (!useMuseUrl && parents.length === 1 && parents[0].museThreadUrl) {
        useMuseUrl = parents[0].museThreadUrl;
        useMuseAcc = parents[0].museAccountId || '';
      }
      if (selectedAccountId && useMuseAcc && selectedAccountId !== useMuseAcc) {
        useMuseUrl = '';
        useMuseAcc = selectedAccountId;
      }

      if (node.kind === 'video') {
        const payload = {
          prompt: node.prompt,
          model: 'muse-video',
          edit_mode: node.editMode || 'auto',
          auto_concat: Boolean(node.autoConcat),
          consistency_lock: Boolean(this.consistencyLock),
        };
        if (node.aspectRatio) payload.aspect_ratio = node.aspectRatio;
        if (node.duration) payload.duration = node.duration;
        if (node.threadId) payload.thread_id = node.threadId;
        if (useMuseUrl) payload.muse_thread_url = useMuseUrl;
        if (selectedAccountId) payload.account_id = selectedAccountId;
        else if (useMuseUrl && useMuseAcc) payload.account_id = useMuseAcc;
        if (anchorAdded > 0) {
          payload.extra = '附带的参考图片为固定角色与场景视觉锚点，请严格保持人物五官、发型、服装与色调一致性';
        }

        if (parents.length === 1 && parents[0].kind === 'video') {
          if (parents[0].taskId && !parents[0].isMerged) payload.parent_task_id = parents[0].taskId;
          if (parents[0].filename) payload.parent_media = parents[0].filename;
          if (images.length) payload.images = images;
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
        if (useMuseUrl) payload.muse_thread_url = useMuseUrl;
        if (selectedAccountId) payload.account_id = selectedAccountId;
        else if (useMuseUrl && useMuseAcc) payload.account_id = useMuseAcc;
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
          const mUrl = (st.result && st.result.muse_thread_url) || st.muse_thread_url || '';
          const mAcc = (st.result && st.result.muse_account_id) || st.muse_account_id || st.account || '';
          if (mUrl) live.museThreadUrl = mUrl;
          if (mAcc) live.museAccountId = mAcc;

          const mergedFn = (st.result && st.result.merged_filename) || '';
          const mergedDur = Number((st.result && st.result.merged_duration) || 0);
          if (mergedFn && !this.nodes.some(x => x.isMerged && x.filename === mergedFn)) {
            const mId = `n_m_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
            const mNode = {
              id: mId,
              kind: 'video',
              status: 'completed',
              progress: 100,
              isMerged: true,
              aspectRatio: live.aspectRatio || '',
              duration: mergedDur > 0 ? Math.round(mergedDur) : 0,
              x: live.x + (live.w || this.DEFAULT_W) + 96,
              y: live.y,
              w: this.DEFAULT_W,
              prompt: `自动拼接完整成片${mergedDur > 0 ? ` (${Math.round(mergedDur)}s)` : ''} · ${String(live.prompt || '').slice(0, 32)}`,
              filename: mergedFn,
              url: '/v1/media/' + encodeURIComponent(mergedFn),
              threadId: live.threadId,
              museThreadUrl: live.museThreadUrl || '',
              museAccountId: live.museAccountId || '',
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
    const originBoardId = this.boardId;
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
      if (this.boardId !== originBoardId) return;
      const live = this.nodes.find(n => n.id === nid);
      if (!live) return;
      const tip = r.in_same_thread
        ? `✓ 已在原 Muse 线程续接：${(r.resolved_reply || choice || '').slice(0, 36)}`
        : `✓ 已合并决策重新派发：${(r.resolved_reply || choice || '').slice(0, 36)}`;
      toast(r.reason ? `${tip}（${r.reason}）` : tip, 'ok');
      this.startPollNode(live.id, live.kind, live.taskId, originBoardId);
    } catch (e) {
      if (this.boardId !== originBoardId) return;
      const live = this.nodes.find(n => n.id === nid);
      if (!live) return;
      live.status = 'failed';
      live.error = e.message;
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
    node.autoConcat = Boolean(this.autoConcat);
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
    const anchors = this.autoAttachAnchors ? this.getAnchorNodes() : [];
    return {
      board_id: this.boardId,
      kind: this.kind,
      aspect_ratio: $('cvRatioSel')?.value || '',
      duration: this.kind === 'video' ? Number($('cvDurSel')?.value || 5) : 0,
      has_ref: parents.length > 0,
      ref_count: parents.length,
      anchor_count: anchors.length,
      ref_kind: parents.length === 1 ? parents[0].kind : (parents.length > 1 ? 'multi' : ''),
      edit_mode: this.vidEditMode || '',
      draft_prompt: ($('cvPromptInput')?.value || '').trim().slice(0, 4000),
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

  /* ========== 节点自定义命名 & 合成顺序标号（#1/#2/#3…） ========== */
  _nextShotOrder() {
    let maxOrd = 0;
    this.nodes.forEach(n => {
      const ord = Number(n.shotOrder || 0);
      if (ord > maxOrd) maxOrd = ord;
    });
    return maxOrd + 1;
  },

  editNodeLabel(nid, onSaved = null) {
    const n = this.nodes.find(x => x.id === nid);
    if (!n) return;
    const suggestedOrd = Number(n.shotOrder || 0) > 0 ? Number(n.shotOrder) : this._nextShotOrder();
    openModal({
      title: '🏷 自定义节点名称 & 合成序号',
      body: `
        <div class="form-group">
          <label>节点自定义名称（方便在画布与合片时间轴中一眼识别）</label>
          <input type="text" id="cvNodeLabelIn" value="${esc(n.label || '')}" placeholder="例如：镜头1 · 雨夜回眸全景（留空清除）" maxlength="60" autocomplete="off">
        </div>
        <div class="form-group">
          <label>合成顺序序号（#1, #2, #3…；填 0 或留空表示不标号）</label>
          <div style="display:flex;gap:6px;align-items:center">
            <input type="number" id="cvNodeOrderIn" min="0" max="999" value="${Number(n.shotOrder || 0) || ''}" placeholder="如 1、2、3" style="width:120px">
            <button type="button" class="btn-ghost btn-xs" id="cvNodeNextOrdBtn">⚡ 顺延为 #${suggestedOrd}</button>
            <button type="button" class="btn-ghost btn-xs" id="cvNodeClearOrdBtn">清空序号</button>
          </div>
          <div class="hint" style="margin-top:6px">标好序号后，点击顶部「🎞 合并成片」将自动按 #1 → #2 → #3 升序排入时间轴。</div>
        </div>`,
      footer: `
        <button type="button" class="btn-ghost" data-no>取消</button>
        <button type="button" class="btn-primary" data-yes>保存标记</button>`,
      onMount: (ov, closeFn) => {
        const lblIn = ov.querySelector('#cvNodeLabelIn');
        const ordIn = ov.querySelector('#cvNodeOrderIn');
        ov.querySelector('#cvNodeNextOrdBtn')?.addEventListener('click', () => {
          if (ordIn) ordIn.value = String(suggestedOrd);
        });
        ov.querySelector('#cvNodeClearOrdBtn')?.addEventListener('click', () => {
          if (ordIn) ordIn.value = '';
        });
        const submit = () => {
          this.pushHistory();
          const labelTxt = (lblIn?.value || '').trim().slice(0, 60);
          const ordVal = Math.max(0, Math.min(999, Math.round(Number(ordIn?.value || 0))));
          n.label = labelTxt;
          n.shotOrder = ordVal > 0 ? ordVal : 0;
          this.renderAll();
          this.scheduleSave();
          closeFn();
          toast(
            (n.shotOrder || n.label)
              ? `✓ 已更新标记：${n.shotOrder ? `#${n.shotOrder} ` : ''}${n.label || ''}`
              : '✓ 已清除该节点自定义标记',
            'ok',
          );
          if (typeof onSaved === 'function') onSaved(n);
        };
        ov.querySelector('[data-no]').onclick = closeFn;
        ov.querySelector('[data-yes]').onclick = submit;
        if (lblIn) {
          lblIn.onkeydown = (e) => { if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); submit(); } };
          setTimeout(() => { lblIn.focus(); lblIn.select(); }, 30);
        }
        if (ordIn) {
          ordIn.onkeydown = (e) => { if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); submit(); } };
        }
      },
    });
  },

  autoNumberSelectedVideos() {
    const vids = this.getSelectedReadyNodes().filter(n => n.kind === 'video');
    if (vids.length < 2) return toast('请按住 Shift 依次选中至少 2 段视频', 'warn');
    this.pushHistory();
    vids.forEach((v, idx) => {
      v.shotOrder = idx + 1;
      if (!v.label) v.label = `镜头 ${idx + 1}`;
    });
    this.renderAll();
    this.scheduleSave();
    toast(`🔢 已按选中顺序为 ${vids.length} 段视频标号为 #1 ~ #${vids.length}，点「🎞 合并成片」即可按序合成`, 'ok');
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

  async extractAndRepairLastFrame(nid) {
    const src = this.nodes.find(n => n.id === nid);
    if (!src || !src.filename) return;
    await this.extractFrameNode(nid, 'last');
    this.setKind('image');
    const inp = $('cvPromptInput');
    if (inp) {
      inp.value = '严格保持原图中人物五官骨骼、脸型、发型、服装面料与画面构图完全一致，仅修复轻微运动模糊、手指细节与边缘伪影，提升皮肤与环境真实胶片清晰度，输出绝对纯净、可直接作为下一段视频首帧的高清画面';
      this._syncPromptCounter();
      inp.focus();
    }
    toast('🧹 已抽出尾帧并切入「改图精修」模式，直接按 Enter 修复清晰后再转下一段视频！', 'ok');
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
});
