/* ============================================
   Muse Canvas Studio · 一键拉片、串行自动连拍、可视化合片时间轴、自动排版与媒体库抽屉 (canvas_studio.js)
   ============================================ */

Object.assign(Canvas, {
  /* ========== 一键拉片拆镜（参考视频自动抽关键帧反推分镜） ========== */
  async breakdownVideoNode(nid) {
    const src = this.nodes.find(n => n.id === nid);
    if (!src || !src.filename) return;
    toast('📽 正在离线抽取参考视频关键帧，准备交由 AI 导演拉片拆镜…');
    try {
      const r = await api(`/admin/media/${encodeURIComponent(src.filename)}/extract-keyframes`, {
        method: 'POST',
        body: JSON.stringify({ count: 4 }),
      });
      if (typeof PromptStudio !== 'undefined' && PromptStudio.openForVideoBreakdown) {
        await PromptStudio.openForVideoBreakdown(src, r.frames || [], r.duration_sec || 0);
      } else {
        toast('✓ 已抽取关键帧', 'ok');
      }
    } catch (e) {
      toast('拉片抽帧失败：' + e.message, 'bad');
    }
  },

  /* ========== 🎬 一键串行全自动连拍成片（对标 LTX Studio / TapNow 链式工作流） ========== */
  _renderSerialPill() {
    const pill = $('cvSerialPill');
    if (!pill) return;
    const st = this._serialState;
    if (!st || (st.boardId && st.boardId !== this.boardId)) {
      pill.hidden = true;
      pill.innerHTML = '';
      return;
    }
    pill.hidden = false;
    const total = st.cards.length;
    if (st.active) {
      const curNum = Math.min(total, st.idx + 1);
      pill.innerHTML = `
        <span>🎬 串行连拍：第 ${curNum}/${total} 镜 ${st.phaseTxt || ''}</span>
        <button type="button" class="danger" onclick="Canvas.stopSerialStoryboard()">⏹ 停止</button>`;
    } else if (st.failedIdx != null) {
      pill.innerHTML = `
        <span>⚠️ 第 ${st.failedIdx + 1}/${total} 镜中断</span>
        <button type="button" class="primary" onclick="Canvas.resumeSerialStoryboard()">▶ 断点续拍</button>
        <button type="button" onclick="Canvas.clearSerialStoryboard()">✕</button>`;
    } else {
      pill.hidden = true;
    }
  },

  stopSerialStoryboard() {
    if (!this._serialState) return;
    this._serialState.stopped = true;
    this._serialState.active = false;
    this._renderSerialPill();
    toast('⏹ 已请求停止串行连拍（当前正在跑的镜头会在后台完成）', 'warn');
  },

  clearSerialStoryboard() {
    this._serialState = null;
    this._renderSerialPill();
  },

  async _waitForNodeDone(nodeId, boardId) {
    while (true) {
      if (!this._serialState || this._serialState.stopped || this.boardId !== boardId || State.page !== 'canvas') {
        return { ok: false, stopped: true };
      }
      const n = this.nodes.find(x => x.id === nodeId);
      if (!n) return { ok: false, error: '节点已被移除' };
      if (n.status === 'completed' && n.filename) return { ok: true, node: n };
      if (n.status === 'failed') return { ok: false, error: n.error || '生成失败', node: n };
      this._serialState.phaseTxt = `(${Math.max(5, Math.min(99, Number(n.progress || 10)))}%)`;
      this._renderSerialPill();
      await new Promise(r => setTimeout(r, 1400));
    }
  },

  async startSerialStoryboard(cards = []) {
    const vidCards = cards.filter(c => c && c.prompt && c.kind !== 'image');
    if (vidCards.length < 2) {
      return toast('至少需要 2 个视频分镜卡片才能串行连拍', 'warn');
    }
    if (this._serialState && this._serialState.active) {
      return toast('当前已有串行连拍任务运行中，请先等待或停止', 'warn');
    }
    const initParents = this.getSelectedReadyNodes();
    this._serialState = {
      active: true,
      stopped: false,
      boardId: this.boardId,
      cards: vidCards,
      idx: 0,
      shotNodeIds: [],
      initParentIds: initParents.map(p => p.id),
      failedIdx: null,
      phaseTxt: '准备中…',
    };
    this._renderSerialPill();
    toast(`🎬 已启动 ${vidCards.length} 镜全自动串行连拍（拍完将自动去接缝拼成完整长片）`, 'ok');
    await this._runSerialLoop();
  },

  async resumeSerialStoryboard() {
    if (!this._serialState || this._serialState.active) return;
    const st = this._serialState;
    if (st.boardId && st.boardId !== this.boardId) {
      return toast('请先切换回原画布后再断点续拍', 'warn');
    }
    if (st.failedIdx != null) {
      st.idx = st.failedIdx;
      st.shotNodeIds = st.shotNodeIds.slice(0, st.failedIdx);
      st.failedIdx = null;
    }
    st.stopped = false;
    st.active = true;
    this._renderSerialPill();
    toast(`▶ 从第 ${st.idx + 1}/${st.cards.length} 镜继续自动连拍…`, 'ok');
    await this._runSerialLoop();
  },

  async _runSerialLoop() {
    const st = this._serialState;
    if (!st) return;
    const originBoardId = st.boardId;
    const stepX = (this.DEFAULT_W || 320) + 72;
    const basePos = this._calcNextNodePos(st.initParentIds.map(id => this.nodes.find(x => x.id === id)).filter(Boolean));

    for (let i = st.idx; i < st.cards.length; i++) {
      if (st.stopped || this.boardId !== originBoardId) {
        st.active = false;
        this._renderSerialPill();
        return;
      }
      st.idx = i;
      st.phaseTxt = '提交中…';
      this._renderSerialPill();

      const c = st.cards[i];
      let parents = [];
      let editMode = 'create';
      if (i === 0) {
        parents = st.initParentIds.map(id => this.nodes.find(x => x.id === id)).filter(x => x && x.filename && x.status === 'completed');
        if (parents.length === 1 && parents[0].kind === 'video') editMode = 'extend_last_frame';
        else if (parents.length) editMode = 'auto';
      } else {
        const prevId = st.shotNodeIds[i - 1];
        const prevNode = this.nodes.find(x => x.id === prevId);
        if (!prevNode || !prevNode.filename) {
          st.active = false;
          st.failedIdx = i;
          this._renderSerialPill();
          return toast(`第 ${i + 1} 镜找不到上一镜视频，已暂停`, 'bad');
        }
        parents = [prevNode];
        editMode = 'extend_last_frame';
      }

      this.pushHistory();
      const nId = `n_ser_${Date.now()}_${i}_${Math.random().toString(36).slice(2, 5)}`;
      const posX = i === 0 ? Math.round(basePos.x) : Math.round((parents[0]?.x ?? basePos.x) + stepX);
      const posY = i === 0 ? Math.round(basePos.y) : Math.round(parents[0]?.y ?? basePos.y);
      const node = {
        id: nId,
        kind: 'video',
        status: 'queued',
        progress: 6,
        x: posX,
        y: posY,
        w: this.DEFAULT_W,
        label: (c.title || `镜头 ${i + 1}`).slice(0, 60),
        shotOrder: i + 1,
        prompt: c.prompt,
        aspectRatio: c.aspect_ratio || ($('cvRatioSel')?.value || '16:9'),
        duration: Number(c.duration) || Number($('cvDurSel')?.value || 10),
        editMode,
        autoConcat: false, // 串行结束时一次性无损合并全部镜头，避免重复重编码
        threadId: parents[0]?.threadId || '',
        museThreadUrl: parents[0]?.museThreadUrl || '',
        museAccountId: parents[0]?.museAccountId || '',
        accountId: $('cvAccSel')?.value || '',
        parentIds: parents.map(p => p.id),
      };
      this.nodes.push(node);
      parents.forEach(p => {
        const isExt = p.kind === 'video' && editMode === 'extend_last_frame';
        this.addEdge(p.id, nId, isExt ? 'extend' : 'i2v', isExt ? `连拍镜头 ${i + 1}` : '首帧开拍');
      });
      this.selectedIds = new Set([nId]);
      this.renderAll();
      this.scheduleSave();

      await this._submitNodeTask(node, parents);
      const waitRes = await this._waitForNodeDone(nId, originBoardId);
      if (!waitRes.ok) {
        st.active = false;
        if (!waitRes.stopped) {
          st.failedIdx = i;
          toast(`⚠️ 串行连拍在第 ${i + 1}/${st.cards.length} 镜中断（${waitRes.error || '失败'}），修复或换号后可点顶部「▶ 断点续拍」`, 'warn');
        }
        this._renderSerialPill();
        return;
      }
      st.shotNodeIds[i] = nId;
    }

    // 全部镜头拍摄完成 → 自动离线无缝合片（自动裁去接缝 0.12s 重复帧）
    st.phaseTxt = '合成长片中…';
    this._renderSerialPill();
    const doneNodes = st.shotNodeIds.map(id => this.nodes.find(x => x.id === id)).filter(x => x && x.filename);
    if (doneNodes.length >= 2) {
      try {
        const r = await api('/admin/media/concat', {
          method: 'POST',
          body: JSON.stringify({
            names: doneNodes.map(n => n.filename),
            trim_seam_sec: 0.12,
          }),
        });
        if (this.boardId === originBoardId) {
          this.pushHistory();
          const lastN = doneNodes[doneNodes.length - 1];
          const mId = `n_m_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
          const durSec = Number(r.duration_sec || 0);
          this.nodes.push({
            id: mId,
            kind: 'video',
            status: 'completed',
            progress: 100,
            isMerged: true,
            clipCount: doneNodes.length,
            aspectRatio: lastN.aspectRatio || '',
            duration: durSec > 0 ? Math.round(durSec) : 0,
            x: Math.round(lastN.x + stepX),
            y: Math.round(lastN.y),
            w: this.DEFAULT_W,
            prompt: `串行连拍完整成片（共 ${doneNodes.length} 镜${durSec > 0 ? ` · ${durSec.toFixed(1)}s` : ''}）`,
            filename: r.filename,
            url: r.url,
            threadId: lastN.threadId || '',
            parentIds: doneNodes.map(n => n.id),
          });
          doneNodes.forEach((v, idx) => this.addEdge(v.id, mId, 'merge', `镜头 ${idx + 1}`));
          this.selectedIds = new Set([mId]);
          this.renderAll();
          this.scheduleSave();
          toast(`🎉 全部 ${doneNodes.length} 镜串行连拍并合片完成！成片总时长约 ${durSec > 0 ? durSec.toFixed(1) + ' 秒' : '已就绪'}`, 'ok');
        }
      } catch (e) {
        toast('全部分镜已拍完，但自动合片失败（可在顶部「合并成片」手动拼）：' + e.message, 'warn');
      }
    }
    this._serialState = null;
    this._renderSerialPill();
  },

  /* ========== 🎞 可视化合片时间轴弹窗（支持标号自动排序/自定义命名/排序/查真时长/去接缝/配乐 BGM/淡入淡出） ========== */
  async mergeVideos() {
    const originBoardId = this.boardId;
    const sortByOrderThenPos = (a, b) => {
      const oa = Number(a.shotOrder || 0);
      const ob = Number(b.shotOrder || 0);
      if (oa > 0 && ob > 0) return oa - ob || (a.x - b.x) || (a.y - b.y);
      if (oa > 0) return -1;
      if (ob > 0) return 1;
      return (a.x - b.x) || (a.y - b.y);
    };
    const allVids = this.nodes
      .filter(n => n.kind === 'video' && n.status === 'completed' && n.filename)
      .sort(sortByOrderThenPos);
    if (allVids.length < 2) {
      return toast('请先在画布上生成或导入至少 2 段视频后再打开合片时间轴', 'warn');
    }

    const selVids = this.getSelectedReadyNodes().filter(n => n.kind === 'video');
    const numberedVids = allVids.filter(v => Number(v.shotOrder || 0) > 0);
    let selectedIds = selVids.length >= 2
      ? selVids.map(v => v.id)
      : (numberedVids.length >= 2
        ? numberedVids.map(v => v.id)
        : allVids.filter(v => !v.isMerged).map(v => v.id));
    if (selectedIds.length < 2) {
      selectedIds = allVids.slice(0, Math.min(allVids.length, 4)).map(v => v.id);
    }

    // 探测所有视频真实时长（毫秒级本地解析）
    let durMap = {};
    try {
      const pr = await api('/admin/media/probe', {
        method: 'POST',
        body: JSON.stringify({ names: allVids.map(v => v.filename) }),
      });
      durMap = pr.durations || {};
    } catch (_) {}
    if (this.boardId !== originBoardId) return;

    let bgmFilename = '';
    let bgmLabel = '';

    openModal({
      title: '🎞 可视化合片时间轴（支持按 #标号 排序 · 最高 50 段长片）',
      body: `
        <div class="cv-merge-summary" id="cvMergeSummary">正在计算总时长…</div>
        <div style="font-size:11.5px;font-weight:700;color:var(--text-2);margin-bottom:5px">已加入时间轴的镜头（按播放先后顺序，支持上下调序、直接改名与同步画布标号）：</div>
        <div class="cv-merge-list" id="cvMergeSelectedList"></div>
        <div style="font-size:11.5px;font-weight:700;color:var(--text-2);margin-bottom:5px">画布其他可用视频（点击加入时间轴，支持单段与已合成片自由拼接）：</div>
        <div class="cv-merge-avail" id="cvMergeAvailList"></div>
        <div class="cv-merge-opts">
          <div class="cv-merge-opt-row">
            <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer">
              <input type="checkbox" id="cvMergeTrimSeam" checked>
              <span>✂️ 自动去接缝停顿（后续片段裁去前 0.12s 重复尾帧）</span>
            </label>
            <label style="display:inline-flex;align-items:center;gap:6px;cursor:pointer">
              <input type="checkbox" id="cvMergeFade">
              <span>🌗 片头/片尾平滑淡入淡出 (0.4s)</span>
            </label>
          </div>
          <div class="cv-merge-opt-row">
            <div style="display:inline-flex;align-items:center;gap:6px;flex-wrap:wrap">
              <span>🎵 背景音乐 BGM（可选）：</span>
              <input type="file" id="cvMergeBgmInput" accept="audio/*" hidden>
              <button type="button" class="btn-ghost btn-xs" id="cvMergeBgmPickBtn">上传本地 MP3/M4A/WAV</button>
              <span id="cvMergeBgmName" class="text-muted" style="font-size:11.5px">未添加（保持原声/静音）</span>
              <button type="button" class="btn-ghost btn-xs" id="cvMergeBgmClear" hidden>× 清除</button>
            </div>
            <label style="display:inline-flex;align-items:center;gap:5px;font-size:11.5px">
              音量 <input type="range" id="cvMergeBgmVol" min="0.05" max="1" step="0.05" value="0.35" style="width:76px">
              <span id="cvMergeBgmVolVal">35%</span>
            </label>
          </div>
        </div>`,
      footer: `
        <button type="button" class="btn-ghost" data-no>取消</button>
        <button type="button" class="btn-primary" id="cvMergeRunBtn">🎞 开始离线合成长片</button>`,
      onMount: (ov, closeFn) => {
        const getDur = (n) => Number(durMap[n.filename] || n.duration || 10);
        const trimMap = {};
        allVids.forEach(v => { trimMap[v.id] = Number(v.trimSec || 0); });
        const effectiveDur = (n, trimOn, idx) => {
          const avail = Math.max(0.5, getDur(n) - (trimOn && idx > 0 ? 0.12 : 0));
          const reqT = Number(trimMap[n.id] || 0);
          return reqT > 0.1 ? Math.min(avail, reqT) : avail;
        };
        const displayTitle = (n) => (n.label && String(n.label).trim())
          ? n.label
          : (n.prompt || n.filename).slice(0, 38);

        const renderTimeline = () => {
          const selNodes = selectedIds.map(id => allVids.find(v => v.id === id)).filter(Boolean);
          const trimOn = Boolean(ov.querySelector('#cvMergeTrimSeam')?.checked);
          const totalSec = selNodes.reduce((acc, n, i) => acc + effectiveDur(n, trimOn, i), 0);
          const sumEl = ov.querySelector('#cvMergeSummary');
          if (sumEl) {
            sumEl.innerHTML = `
              <span>已选 <b>${selNodes.length}</b> 段 · 预计总时长 <b>${totalSec.toFixed(1)} 秒</b>${selNodes.length < 2 ? ' <span style="color:#dc2626">（至少需 2 段）</span>' : ''}</span>
              <span style="display:inline-flex;gap:5px;flex-wrap:wrap">
                <button type="button" class="btn-ghost btn-xs" id="cvMergeSortByNum" title="只挑选并按画布已标的 #1/#2/#3 序号升序排列">🔢 按#标号排序</button>
                <button type="button" class="btn-ghost btn-xs" id="cvMergeSyncNums" title="把当前时间轴里的播放顺序回写为画布上的 #1~#N 标号">📌 同步标号到画布</button>
                <button type="button" class="btn-ghost btn-xs" id="cvMergeSelectAllRaw">选全部单段</button>
              </span>`;
            sumEl.querySelector('#cvMergeSortByNum')?.addEventListener('click', () => {
              const marked = allVids.filter(v => Number(v.shotOrder || 0) > 0).sort(sortByOrderThenPos);
              if (marked.length >= 2) {
                selectedIds = marked.map(v => v.id);
                renderTimeline();
                toast(`✓ 已按画布 #标号 自动排入 ${marked.length} 段视频`, 'ok');
              } else {
                selectedIds.sort((idA, idB) => sortByOrderThenPos(
                  allVids.find(v => v.id === idA) || {},
                  allVids.find(v => v.id === idB) || {},
                ));
                renderTimeline();
                toast('画布中标号视频少于 2 段，已按现有标号与位置重排', 'warn');
              }
            });
            sumEl.querySelector('#cvMergeSyncNums')?.addEventListener('click', () => {
              if (!selNodes.length) return;
              this.pushHistory();
              selNodes.forEach((n, i) => {
                n.shotOrder = i + 1;
                if (!n.label) n.label = `镜头 ${i + 1}`;
              });
              this.renderAll();
              this.scheduleSave();
              renderTimeline();
              toast(`📌 已将当前时间轴顺序同步标号 #1 ~ #${selNodes.length} 到画布卡片`, 'ok');
            });
            sumEl.querySelector('#cvMergeSelectAllRaw')?.addEventListener('click', () => {
              selectedIds = allVids.filter(v => !v.isMerged).map(v => v.id);
              if (selectedIds.length < 2) selectedIds = allVids.map(v => v.id);
              renderTimeline();
            });
          }

          const listEl = ov.querySelector('#cvMergeSelectedList');
          if (listEl) {
            listEl.innerHTML = selNodes.length
              ? selNodes.map((n, idx) => {
                  const ordTag = Number(n.shotOrder || 0) > 0 ? `<span class="cv-merge-tag-badge">画布#${Number(n.shotOrder)}</span>` : '';
                  return `
                  <div class="cv-merge-row">
                    <span class="cv-merge-idx">#${idx + 1}</span>
                    <img class="cv-merge-thumb" src="/v1/media/${encodeURIComponent(n.filename)}/thumbnail" alt="" onerror="this.style.visibility='hidden'">
                    <div class="cv-merge-info">
                      <div class="cv-merge-title">${ordTag}${n.isMerged ? '🎞 [成片] ' : '🎬 '}${esc(displayTitle(n))}</div>
                      <div class="cv-merge-sub">${getDur(n).toFixed(1)}s · ${esc(n.aspectRatio || '默认比例')} · ${esc(n.filename.slice(0, 22))}</div>
                    </div>
                    <div class="cv-merge-ops">
                      <label class="cv-batch-trim-lbl" title="可选：按脚本将该镜头裁剪到指定秒数（留空保留全长）">
                        裁至 <input type="number" class="cv-batch-trim-in" data-trim="${esc(n.id)}" min="0" max="120" step="0.5" value="${trimMap[n.id] || ''}" placeholder="全长">s
                      </label>
                      <button type="button" data-rename="${esc(n.id)}" title="直接给该视频自定义命名">✎ 改名</button>
                      <button type="button" data-mv-up="${idx}" ${idx === 0 ? 'disabled' : ''} title="上移">↑</button>
                      <button type="button" data-mv-dn="${idx}" ${idx === selNodes.length - 1 ? 'disabled' : ''} title="下移">↓</button>
                      <button type="button" class="danger" data-rm="${idx}" title="移除">×</button>
                    </div>
                  </div>`;
                }).join('')
              : '<div class="hint" style="padding:10px;text-align:center">请从下方点击添加至少 2 段视频</div>';

            listEl.querySelectorAll('[data-trim]').forEach(el => {
              el.onchange = () => {
                const nid = el.dataset.trim;
                const val = Number(el.value || 0);
                trimMap[nid] = (Number.isFinite(val) && val > 0) ? Math.round(val * 10) / 10 : 0;
                const target = allVids.find(v => v.id === nid);
                if (target) {
                  target.trimSec = trimMap[nid];
                  this.scheduleSave();
                }
                renderTimeline();
              };
            });
            listEl.querySelectorAll('[data-rename]').forEach(b => {
              b.onclick = () => {
                const target = allVids.find(v => v.id === b.dataset.rename);
                if (!target) return;
                const nextName = window.prompt('输入该视频在画布与时间轴里的自定义名称（留空清除）：', target.label || '');
                if (nextName === null) return;
                this.pushHistory();
                target.label = nextName.trim().slice(0, 60);
                this.renderAll();
                this.scheduleSave();
                renderTimeline();
              };
            });
            listEl.querySelectorAll('[data-mv-up]').forEach(b => {
              b.onclick = () => {
                const i = Number(b.dataset.mvUp);
                if (i > 0) { [selectedIds[i - 1], selectedIds[i]] = [selectedIds[i], selectedIds[i - 1]]; renderTimeline(); }
              };
            });
            listEl.querySelectorAll('[data-mv-dn]').forEach(b => {
              b.onclick = () => {
                const i = Number(b.dataset.mvDn);
                if (i < selectedIds.length - 1) { [selectedIds[i + 1], selectedIds[i]] = [selectedIds[i], selectedIds[i + 1]]; renderTimeline(); }
              };
            });
            listEl.querySelectorAll('[data-rm]').forEach(b => {
              b.onclick = () => {
                selectedIds.splice(Number(b.dataset.rm), 1);
                renderTimeline();
              };
            });
          }

          const availEl = ov.querySelector('#cvMergeAvailList');
          if (availEl) {
            const avail = allVids.filter(v => !selectedIds.includes(v.id));
            availEl.innerHTML = avail.length
              ? avail.map(v => `
                  <button type="button" class="cv-merge-avail-chip" data-add="${esc(v.id)}">
                    <span>＋</span>
                    <span>${Number(v.shotOrder || 0) > 0 ? `#${Number(v.shotOrder)} ` : ''}${v.isMerged ? '🎞成片' : '🎬'} · ${getDur(v).toFixed(1)}s · ${esc(displayTitle(v).slice(0, 16))}</span>
                  </button>`).join('')
              : '<span class="text-muted" style="font-size:11.5px">画布上的视频已全部加入时间轴（可在上方调序或移除）</span>';
            availEl.querySelectorAll('[data-add]').forEach(b => {
              b.onclick = () => {
                if (selectedIds.length >= 50) return toast('单次最多拼接 50 段视频', 'warn');
                selectedIds.push(b.dataset.add);
                renderTimeline();
              };
            });
          }

          const runBtn = ov.querySelector('#cvMergeRunBtn');
          if (runBtn) runBtn.disabled = selNodes.length < 2;
        };

        ov.querySelector('#cvMergeTrimSeam')?.addEventListener('change', renderTimeline);
        const volSlider = ov.querySelector('#cvMergeBgmVol');
        const volVal = ov.querySelector('#cvMergeBgmVolVal');
        if (volSlider && volVal) {
          volSlider.oninput = () => { volVal.textContent = `${Math.round(Number(volSlider.value) * 100)}%`; };
        }
        const bgmIn = ov.querySelector('#cvMergeBgmInput');
        const bgmNameEl = ov.querySelector('#cvMergeBgmName');
        const bgmClearBtn = ov.querySelector('#cvMergeBgmClear');
        ov.querySelector('#cvMergeBgmPickBtn')?.addEventListener('click', () => bgmIn?.click());
        bgmClearBtn?.addEventListener('click', () => {
          bgmFilename = '';
          bgmLabel = '';
          if (bgmNameEl) bgmNameEl.textContent = '未添加（保持原声/静音）';
          bgmClearBtn.hidden = true;
        });
        bgmIn?.addEventListener('change', async () => {
          const f = bgmIn.files && bgmIn.files[0];
          if (!f) return;
          if (bgmNameEl) bgmNameEl.textContent = '上传音频中…';
          try {
            const fd = new FormData();
            fd.append('file', f);
            const headers = {};
            if (State.key) headers['Authorization'] = 'Bearer ' + State.key;
            const resp = await fetch('/admin/media/upload', {
              method: 'POST',
              headers,
              body: fd,
            });
            const up = await resp.json();
            if (!resp.ok) throw new Error(up.detail || '上传失败');
            bgmFilename = up.filename;
            bgmLabel = f.name;
            if (bgmNameEl) bgmNameEl.textContent = `🎵 ${bgmLabel}`;
            if (bgmClearBtn) bgmClearBtn.hidden = false;
            toast('✓ 背景音乐已上传就绪', 'ok');
          } catch (e) {
            if (bgmNameEl) bgmNameEl.textContent = '上传失败：' + e.message;
            toast('上传音频失败：' + e.message, 'bad');
          } finally {
            bgmIn.value = '';
          }
        });

        ov.querySelector('[data-no]').onclick = closeFn;
        const runBtn = ov.querySelector('#cvMergeRunBtn');
        runBtn.onclick = async () => {
          const vids = selectedIds.map(id => allVids.find(v => v.id === id)).filter(Boolean);
          if (vids.length < 2) return;
          runBtn.disabled = true;
          runBtn.textContent = `正在离线合成 ${vids.length} 段…`;
          const trimSeam = ov.querySelector('#cvMergeTrimSeam')?.checked ? 0.12 : 0.0;
          const fadeSec = ov.querySelector('#cvMergeFade')?.checked ? 0.4 : 0.0;
          const bgmVol = Number(ov.querySelector('#cvMergeBgmVol')?.value || 0.35);
          try {
            const clipTrims = vids.map(v => Number(trimMap[v.id] || 0));
            const r = await api('/admin/media/concat', {
              method: 'POST',
              body: JSON.stringify({
                names: vids.map(v => v.filename),
                trim_seam_sec: trimSeam,
                bgm_filename: bgmFilename,
                bgm_volume: bgmVol,
                fade_sec: fadeSec,
                clip_trims: clipTrims.some(t => t > 0.1) ? clipTrims : undefined,
              }),
            });
            closeFn();
            if (this.boardId !== originBoardId) return;
            this.pushHistory();
            const pos = this._calcNextNodePos(vids);
            const mId = `n_m_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
            const durSec = Number(r.duration_sec || 0);
            this.nodes.push({
              id: mId,
              kind: 'video',
              status: 'completed',
              progress: 100,
              isMerged: true,
              clipCount: vids.length,
              aspectRatio: vids[0]?.aspectRatio || '',
              duration: durSec > 0 ? Math.round(durSec) : 0,
              x: pos.x,
              y: pos.y,
              w: this.DEFAULT_W,
              prompt: `完整成片（共 ${vids.length} 段${durSec > 0 ? ` · ${durSec.toFixed(1)}s` : ''}${bgmLabel ? ' · 含BGM' : ''}）`,
              filename: r.filename,
              url: r.url,
              threadId: vids[vids.length - 1]?.threadId || '',
              parentIds: vids.map(v => v.id),
            });
            vids.forEach((v, i) => this.addEdge(v.id, mId, 'merge', `镜头 ${i + 1}`));
            this.selectedIds = new Set([mId]);
            this.renderAll();
            this.scheduleSave();
            toast(`🎉 已合成 ${vids.length} 段长片（总时长 ${durSec > 0 ? durSec.toFixed(1) + 's' : '已落盘'}）并添加到画布`, 'ok');
          } catch (e) {
            runBtn.disabled = false;
            runBtn.textContent = '🎞 开始离线合成长片';
            toast('视频合并失败：' + e.message, 'bad');
          }
        };

        renderTimeline();
      },
    });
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
      const studioParams = (typeof PromptStudio !== 'undefined' && PromptStudio._getCurrentParams)
        ? PromptStudio._getCurrentParams()
        : {};
      const r = await api('/admin/canvas/enhance-prompt', {
        method: 'POST',
        body: JSON.stringify({
          prompt: raw,
          kind: this.kind,
          edit_mode: this.vidEditMode,
          aspect_ratio: ratio,
          duration: dur || null,
          has_ref: this.getSelectedReadyNodes().length > 0 || (this.autoAttachAnchors && this.getAnchorNodes().length > 0),
          params: studioParams,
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

  duplicateNode(nid) {
    const src = this.nodes.find(x => x.id === nid);
    if (!src) return;
    this.pushHistory();
    const copy = JSON.parse(JSON.stringify(src));
    copy.id = 'n_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 6);
    copy.x = Math.round((src.x || 0) + 46);
    copy.y = Math.round((src.y || 0) + 46);
    copy.parentIds = [];
    this.nodes.push(copy);
    this.selectedIds = new Set([copy.id]);
    this.renderAll();
    this.scheduleSave();
    toast('✓ 已复制节点，可直接微调提示词做 A/B 对比', 'ok');
  },

  filterNodes(query = '') {
    this._filterQuery = String(query || '').trim().toLowerCase();
    this._filterMatches = [];
    this._filterIdx = -1;
    const q = this._filterQuery;
    document.querySelectorAll('#cvNodesLayer .cv-node').forEach(el => {
      const nid = el.dataset.nid;
      const n = this.nodes.find(x => x.id === nid);
      if (!q || !n) {
        el.classList.remove('is-filter-dim', 'is-filter-hit');
        return;
      }
      const hay = `${n.shotOrder ? '#' + n.shotOrder : ''} ${n.label || ''} ${n.prompt || ''} ${n.filename || ''} ${n.kind || ''} ${n.aspectRatio || ''} ${n.text || ''}`.toLowerCase();
      const hit = hay.includes(q);
      el.classList.toggle('is-filter-hit', hit);
      el.classList.toggle('is-filter-dim', !hit);
      if (hit) this._filterMatches.push(n);
    });
  },

  focusNextFilteredNode() {
    const list = this._filterMatches || [];
    if (!list.length) {
      if (this._filterQuery) toast('未找到匹配的画布节点', 'warn');
      return;
    }
    this._filterIdx = ((this._filterIdx ?? -1) + 1) % list.length;
    const n = list[this._filterIdx];
    const vp = $('cvViewport');
    if (!vp) return;
    const rect = vp.getBoundingClientRect();
    const sz = this._measureNodeWorldSize(n);
    const z = this.viewport.zoom || 1;
    this.viewport.x = Math.round(rect.width / 2 - (n.x + sz.w / 2) * z);
    this.viewport.y = Math.round((rect.height - 140) / 2 - (n.y + sz.h / 2) * z);
    this.selectedIds = new Set([n.id]);
    this.applyViewport();
    this.syncSelectionDom();
    this.renderComposerContext();
  },

  deleteNode(nid) {
    this.pushHistory();
    if (this._pollTimers.has(nid)) {
      clearTimeout(this._pollTimers.get(nid));
      this._pollTimers.delete(nid);
    }
    if (this._pollTokens) this._pollTokens.set(nid, (this._pollTokens.get(nid) || 0) + 1);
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
        clearTimeout(this._pollTimers.get(id));
        this._pollTimers.delete(id);
      }
      if (this._pollTokens) this._pollTokens.set(id, (this._pollTokens.get(id) || 0) + 1);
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

  /* ========== 智能血缘树自动整齐排版（严格按 1.0 世界坐标尺寸防缩放失真） ========== */
  _measureNodeWorldSize(n) {
    const w = Math.round(n.w || (n.kind === 'note' ? this.NOTE_W : this.DEFAULT_W));
    if (n.kind === 'note') {
      const txtLen = String(n.prompt || n.text || '').length;
      return { w, h: Math.max(190, Math.min(360, 145 + Math.ceil(txtLen / 22) * 20)) };
    }
    if (n.status === 'queued' || n.status === 'processing') {
      return { w, h: 256 };
    }
    if (n.status === 'failed') {
      return { w, h: n.needsInput ? 440 : 250 };
    }

    // 按 1.0 基准宽度独立计算媒体与底栏高度，完全免疫当前画布缩放（z > 1.2 或 z < 0.65）带来的 DOM 测算畸变
    const innerW = Math.max(180, w - 16);
    const el = document.querySelector(`.cv-node[data-nid="${CSS.escape(n.id)}"]`);
    let mediaH = 0;
    if (el) {
      const vid = el.querySelector('.cv-node-media video');
      const img = el.querySelector('.cv-node-media img');
      if (vid && vid.videoWidth > 0 && vid.videoHeight > 0) {
        mediaH = Math.min(480, Math.round(innerW * (vid.videoHeight / vid.videoWidth)));
      } else if (img && img.naturalWidth > 0 && img.naturalHeight > 0) {
        mediaH = Math.min(480, Math.round(innerW * (img.naturalHeight / img.naturalWidth)));
      }
    }
    if (!mediaH) {
      const ar = String(n.aspectRatio || '');
      if (ar === '9:16') mediaH = Math.min(480, Math.round(innerW * (16 / 9)));
      else if (ar === '3:4') mediaH = Math.min(480, Math.round(innerW * (4 / 3)));
      else if (ar === '1:1') mediaH = Math.min(480, innerW);
      else if (ar === '4:3') mediaH = Math.round(innerW * 0.75);
      else mediaH = Math.round(innerW * (9 / 16));
    }
    const chromeH = 44 + (n._expanded ? 210 : 104);
    return { w, h: mediaH + chromeH };
  },

  autoLayout() {
    if (!this.nodes.length) return;
    this.pushHistory();

    const nodeMap = new Map(this.nodes.map(n => [n.id, n]));
    const sizeMap = new Map(this.nodes.map(n => [n.id, this._measureNodeWorldSize(n)]));
    const incoming = new Map();
    const adj = new Map();
    this.nodes.forEach(n => {
      incoming.set(n.id, []);
      adj.set(n.id, new Set());
    });
    this.edges.forEach(e => {
      if (nodeMap.has(e.from) && nodeMap.has(e.to) && e.from !== e.to) {
        incoming.get(e.to).push(e.from);
        adj.get(e.from).add(e.to);
        adj.get(e.to).add(e.from);
      }
    });

    // 1. 按连通分量拆分为「有连线的创作演化链」与「独立单节点」
    const visited = new Set();
    const chains = [];
    const standalones = [];
    this.nodes.forEach(n => {
      if (visited.has(n.id)) return;
      const comp = [];
      const q = [n.id];
      visited.add(n.id);
      while (q.length) {
        const cur = q.shift();
        comp.push(nodeMap.get(cur));
        adj.get(cur).forEach(nb => {
          if (!visited.has(nb)) {
            visited.add(nb);
            q.push(nb);
          }
        });
      }
      if (comp.length > 1) chains.push(comp);
      else standalones.push(comp[0]);
    });

    const GAP_X = 92;
    const GAP_Y = 52;
    const CHAIN_GAP_Y = 76;
    let curGroupY = 60;

    // 2. 逐条创作演化链按拓扑列宽 + 基准卡片高度精准排布，绝不重叠
    chains.sort((a, b) => Math.min(...a.map(x => x.y)) - Math.min(...b.map(x => x.y)));
    chains.forEach(comp => {
      const compIds = new Set(comp.map(x => x.id));
      const depthMap = new Map();
      const calcDepth = (id, stack = new Set()) => {
        if (depthMap.has(id)) return depthMap.get(id);
        if (stack.has(id)) return 0;
        stack.add(id);
        const ps = (incoming.get(id) || []).filter(p => compIds.has(p));
        const d = ps.length ? (Math.max(...ps.map(p => calcDepth(p, stack))) + 1) : 0;
        stack.delete(id);
        depthMap.set(id, d);
        return d;
      };
      comp.forEach(n => calcDepth(n.id));

      const cols = new Map();
      comp.forEach(n => {
        const c = depthMap.get(n.id) || 0;
        if (!cols.has(c)) cols.set(c, []);
        cols.get(c).push(n);
      });
      const colKeys = Array.from(cols.keys()).sort((a, b) => a - b);
      const colX = new Map();
      let xCursor = 60;
      colKeys.forEach(c => {
        colX.set(c, xCursor);
        const maxW = Math.max(...cols.get(c).map(n => sizeMap.get(n.id).w));
        xCursor += maxW + GAP_X;
      });

      let groupBottom = curGroupY;
      colKeys.forEach(c => {
        const list = cols.get(c);
        // 仅对齐前置列（depth < c）的父节点，避免手动成环时读取未排布的旧 Y 导致漂移
        const prevParents = (nid) => (incoming.get(nid) || []).filter(p => compIds.has(p) && (depthMap.get(p) ?? 0) < c);
        list.sort((a, b) => {
          const pa = prevParents(a.id);
          const pb = prevParents(b.id);
          const ya = pa.length ? Math.min(...pa.map(p => nodeMap.get(p).y)) : a.y;
          const yb = pb.length ? Math.min(...pb.map(p => nodeMap.get(p).y)) : b.y;
          return ya - yb;
        });
        let yCursor = curGroupY;
        list.forEach(n => {
          const ps = prevParents(n.id);
          const idealY = ps.length ? Math.min(...ps.map(p => nodeMap.get(p).y)) : yCursor;
          n.x = Math.round(colX.get(c));
          n.y = Math.round(Math.max(yCursor, idealY));
          const nh = sizeMap.get(n.id).h;
          yCursor = n.y + nh + GAP_Y;
          groupBottom = Math.max(groupBottom, n.y + nh);
        });
      });
      curGroupY = groupBottom + CHAIN_GAP_Y;
    });

    // 3. 独立单节点按瀑布流多列排布（最多 3 列，最短列优先），兼顾 9:16 竖卡与 16:9 横卡
    if (standalones.length) {
      standalones.sort((a, b) => (a.y - b.y) || (a.x - b.x));
      const colCount = Math.min(3, Math.max(1, standalones.length));
      const maxCardW = Math.max(...standalones.map(n => sizeMap.get(n.id).w));
      const colBottoms = new Array(colCount).fill(curGroupY);
      standalones.forEach(n => {
        let bestCol = 0;
        for (let i = 1; i < colCount; i++) {
          if (colBottoms[i] < colBottoms[bestCol]) bestCol = i;
        }
        n.x = Math.round(60 + bestCol * (maxCardW + 72));
        n.y = Math.round(colBottoms[bestCol]);
        colBottoms[bestCol] = n.y + sizeMap.get(n.id).h + GAP_Y;
      });
    }

    this.renderAll();
    this.fitView();
    this.scheduleSave();
    toast('✓ 已按真实卡片尺寸与创作链防重叠排版', 'ok');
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
});
