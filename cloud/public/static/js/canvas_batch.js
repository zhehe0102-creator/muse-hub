/* ============================================
   Muse Canvas Studio · 全自动一键制片台 (canvas_batch.js)
   核心体验：
   1. 把想要的场景、故事要求或完整剧本直接交上去 → 点「🚀 一键全自动生成并合成」
   2. 自动 AI 智能拆镜（提取全局画风/角色尾巴 + 连贯镜头；后端未更新或离线时自动无缝回退本地解析，绝不瘫痪）
   3. 全程锁定同一个 Muse 对话线程（muse_thread_url）逐镜顺延生成，默认衔接上一镜尾帧确保人物/光影/场景前后一致
   4. 若 Muse 中途弹出反问/确认选项，自动回复确认继续出片；若当前账号满额 100%，自动换健康号并携尾帧+风格锁无缝接力
   5. 全部镜头拍完自动离线去接缝合成完整成片，并支持随时输入新场景在原 Muse 对话里「⏭ 顺延接着生成并重新合成」
   ============================================ */

Object.assign(Canvas, {
  _batchRunner: null,

  _batchProjKey(boardId) {
    return `muse_cv_batch_proj_v1_${boardId || this.boardId || 'default'}`;
  },

  _loadBatchProject(boardId = null) {
    const key = this._batchProjKey(boardId);
    try {
      const raw = JSON.parse(localStorage.getItem(key) || 'null');
      if (raw && typeof raw === 'object' && Array.isArray(raw.shots)) {
        return {
          title: String(raw.title || '全自动同对话制片项目'),
          rawDraft: String(raw.rawDraft || ''),
          globalTail: String(raw.globalTail || ''),
          aspectRatio: String(raw.aspectRatio || $('cvRatioSel')?.value || '16:9'),
          genDuration: Number(raw.genDuration || $('cvDurSel')?.value || 10),
          batchSize: Math.max(1, Math.min(50, Number(raw.batchSize || 50))),
          runMode: raw.runMode === 'parallel' ? 'parallel' : 'same_thread',
          // 默认开启尾帧顺延 + 拍完自动合成，实现交上场景就全自动连拍合成
          chainLastFrame: raw.chainLastFrame !== undefined ? Boolean(raw.chainLastFrame) : true,
          autoMergeAfter: raw.autoMergeAfter !== undefined ? Boolean(raw.autoMergeAfter) : true,
          museThreadUrl: String(raw.museThreadUrl || ''),
          museAccountId: String(raw.museAccountId || ''),
          mergedNodeId: String(raw.mergedNodeId || ''),
          shots: raw.shots.map((s, idx) => ({
            id: s.id || `sh_${Date.now()}_${idx}`,
            order: Number(s.order || (idx + 1)),
            title: String(s.title || `第${idx + 1}镜`),
            prompt: String(s.prompt || ''),
            trimSec: Number(s.trimSec || 0),
            duration: Number(s.duration || 0),
            nodeId: String(s.nodeId || ''),
          })),
        };
      }
    } catch (_) {}
    return {
      title: '全自动同对话制片项目',
      rawDraft: '',
      globalTail: '',
      aspectRatio: $('cvRatioSel')?.value || '16:9',
      genDuration: Number($('cvDurSel')?.value || 10),
      batchSize: 50,
      runMode: 'same_thread',
      chainLastFrame: true,
      autoMergeAfter: true,
      museThreadUrl: '',
      museAccountId: '',
      mergedNodeId: '',
      shots: [],
    };
  },

  _saveBatchProject(proj, boardId = null) {
    try {
      localStorage.setItem(this._batchProjKey(boardId), JSON.stringify(proj));
    } catch (_) {}
    this.renderBatchPill();
  },

  _getBatchShotStatus(shot) {
    if (!shot.nodeId) return { state: 'pending', label: '待拍', node: null };
    const node = this.nodes.find(n => n.id === shot.nodeId);
    if (!node) return { state: 'pending', label: '待拍', node: null };
    if (node.status === 'completed' && node.filename) return { state: 'done', label: '已出片', node };
    if (node.status === 'failed') return { state: 'failed', label: '失败', node };
    return { state: 'running', label: `生成中 ${Math.max(5, Number(node.progress || 10))}%`, node };
  },

  _batchProgressStats(proj) {
    const shots = (proj && proj.shots) || [];
    let done = 0, running = 0, failed = 0, pending = 0;
    const pendingShots = [];
    const failedShots = [];
    const doneNodes = [];
    shots.forEach(s => {
      const st = this._getBatchShotStatus(s);
      if (st.state === 'done') { done += 1; doneNodes.push(st.node); }
      else if (st.state === 'running') running += 1;
      else if (st.state === 'failed') { failed += 1; failedShots.push(s); }
      else { pending += 1; pendingShots.push(s); }
    });
    return { total: shots.length, done, running, failed, pending, pendingShots, failedShots, doneNodes };
  },

  stopBatchRunner() {
    if (!this._batchRunner) return;
    this._batchRunner.stopped = true;
    this._batchRunner.active = false;
    this.renderBatchPill();
    toast('⏹ 已暂停自动连拍（当前正在生成的这一镜会在后台完成后自动保存）', 'warn');
  },

  renderBatchPill() {
    const pill = $('cvBatchPill');
    if (!pill) return;
    const runner = this._batchRunner;
    if (runner && runner.active && runner.boardId === this.boardId) {
      pill.hidden = false;
      pill.innerHTML = `
        <span onclick="Canvas.openBatchStudio()" style="cursor:pointer" title="点击查看制片台详情">🧵 自动连拍 第 ${runner.curOrder} 镜 (${runner.curIdx}/${runner.total}) ${esc(runner.phaseTxt || '')}</span>
        <button type="button" class="danger" onclick="Canvas.stopBatchRunner()">⏹ 暂停</button>`;
      return;
    }
    const proj = this._loadBatchProject();
    if (!proj.shots.length) {
      pill.hidden = true;
      pill.innerHTML = '';
      return;
    }
    const st = this._batchProgressStats(proj);
    pill.hidden = false;
    const hasLeft = st.pendingShots.length > 0 || st.failedShots.length > 0;
    pill.innerHTML = `
      <span onclick="Canvas.openBatchStudio()" style="cursor:pointer" title="点击打开制片台继续顺延拍下一段或微调分镜">🎬 制片 ${st.done}/${st.total}${st.running ? ` · 跑${st.running}` : ''}${st.failed ? ` · 败${st.failed}` : ''}</span>
      ${hasLeft ? `<button type="button" class="primary" onclick="Canvas.runNextBatchFromToolbar()">▶ 续拍剩余(${st.pending + st.failed})</button>` : `<button type="button" class="primary" onclick="Canvas.openBatchStudio(true)">⏭ 顺延接着拍</button>`}
      ${st.done >= 2 ? `<button type="button" onclick="Canvas.mergeBatchProject()" title="按 #1~#${st.total} 顺序打开合片时间轴或重新合成">🎞 合片(${st.done})</button>` : ''}`;
  },

  /**
   * 离线智能切分引擎（同时作为 AI 拆镜未启用时的精准兜底）：
   * 1. 若脚本采用【1. 画幅…】【2. 胶片…】【5. 分镜脚本】【6. 音轨】【7. 硬规则】【8. 黑名单】分区结构，
   *    精准识别【分镜脚本】分区，仅在该分区内提取真实镜头（绝不把【4】光源、【6】音轨、【7】1~5规则或【8】黑名单误拆为镜头！），
   *    同时自动将【音轨】中匹配时间码的拟音/对白并入对应镜头，把其余所有全局硬锁与黑名单汇总到 globalTail；
   * 2. 避免将 16:9 / 9:16 画幅比例误判为编号；
   * 3. 支持 `- 镜头 1（0.0–5.0秒｜...）：`、`第1镜`、`Shot 1`、箭头串写及普通自然段场景。
   */
  parseBatchScriptText(rawText) {
    const text = String(rawText || '').replace(/\r\n/g, '\n').trim();
    if (!text) return { globalTail: '', shots: [] };

    const cleanTitle = s => String(s || '')
      .replace(/^[-*•#【\[\s]+/, '')
      .replace(/[】\]*:：\s]+$/, '')
      .trim()
      .slice(0, 40);

    const extractTrimSec = (line) => {
      // 仅从行首标题/括号规格区提取时长（如「镜头 1（0.0-5.0秒）」「（3.5s）」），不误抓正文里的“停顿 2 秒”
      const headPart = String(line || '').split(/[:：]/)[0].slice(0, 48);
      const mRange = headPart.match(/(\d+(?:\.\d+)?)\s*[-–—~～]\s*(\d+(?:\.\d+)?)\s*(?:s|sec|秒)/i);
      if (mRange) {
        const diff = Number(mRange[2]) - Number(mRange[1]);
        if (Number.isFinite(diff) && diff >= 0.5 && diff <= 15) {
          return Math.round(diff * 10) / 10;
        }
      }
      const mTrim = headPart.match(/[（(\[]\s*(\d+(?:\.\d+)?)\s*(?:s|sec|秒)\s*[）)\]]/i);
      if (mTrim) {
        const val = Number(mTrim[1]);
        if (Number.isFinite(val) && val >= 0.5 && val <= 10) {
          return Math.round(val * 10) / 10;
        }
      }
      return 0;
    };

    const explicitShotRe = /^(?:[-*•#>\s]*)?(?:【\s*)?(?:第\s*\d+\s*镜|镜头\s*\d+|分镜\s*\d+|shot\s*\d+|scene\s*\d+)(?!\s*[-–—~～]\s*\d)/i;
    const bracketHeaderRe = /^【[^】]{2,64}】$/;
    const shotSectionTitleRe = /(?:分镜脚本|电影分镜|分镜表|分镜清单|逐秒.*镜|镜头列表|分镜列表|shot\s*list|storyboard)/i;
    const audioSectionTitleRe = /(?:音轨|音效|拟音|声学|对白|配乐|audio|sound)/i;
    const globalSpecRe = /^(?:【|\[|#+\s*|\*\*\s*)?(?:\d+\s*[.、:：)\]]\s*)?(?:画幅|机位|摄影机|摄影|镜头规格|电影剪辑|剪辑硬锁|胶片|颗粒|光学|调色|色彩|布光|光影|灯光|光源|物理光源|角色|人物设定|人设|跨镜|连续性|总控|固定设定|全局|通用|硬锁|规范|铁律|硬规则|物理|解剖|旁白|配乐|音效|音轨|声学|对白|bgm|去\s*ai|违禁|黑名单|avoid|负面|禁止|严禁|风格|总纲|制作说明|注意|要求)/i;

    const splitBlocksToShots = (blkList, audioByRange = new Map()) => {
      return blkList.slice(0, 50).map((blk, idx) => {
        const bLines = blk.split('\n').map(x => x.trim()).filter(Boolean);
        const first = bLines[0] || '';
        const rest = bLines.slice(1).join('\n').trim();
        let title = `第${idx + 1}镜`;
        let prompt = blk;
        const trimSec = extractTrimSec(first);

        if (rest) {
          title = cleanTitle(first) || title;
          prompt = rest;
        } else {
          const mSplit = first.match(/^([^:：]{2,42})[:：]\s*(.+)$/);
          if (mSplit && !/^\d+$/.test(mSplit[1].trim())) {
            title = cleanTitle(mSplit[1]) || title;
            prompt = mSplit[2].trim();
          } else {
            const mHead = first.match(/^(?:[-*•\s]*)?((?:第\s*\d+\s*镜|镜头\s*\d+|分镜\s*\d+|shot\s*\d+|\d+\s*[.、)])\s*[^\s，,。]{0,18})\s+(.+)$/i);
            if (mHead) {
              title = cleanTitle(mHead[1]) || title;
              prompt = mHead[2].trim();
            } else {
              prompt = first.replace(/^[-*•\s]*/, '').replace(/^\d+\s*[.、)]\s*/, '').trim();
            }
          }
        }

        // 若音轨区有匹配同一时间段的拟音描述，自动附加到该镜提示词末尾
        const mRange = first.match(/(\d+(?:\.\d+)?)\s*[-–—~～]\s*(\d+(?:\.\d+)?)\s*(?:s|sec|秒)/i);
        if (mRange && audioByRange.size) {
          const rKey = `${Number(mRange[1])}-${Number(mRange[2])}`;
          const cue = audioByRange.get(rKey);
          if (cue && !prompt.includes(cue.slice(0, 12))) {
            prompt = `${prompt}\n同期音轨：${cue}`;
          }
        }

        const dur = trimSec > 0 ? (trimSec <= 5 ? 5 : (trimSec <= 8 ? 8 : 10)) : 0;
        return {
          id: `sh_${Date.now()}_${idx}_${Math.random().toString(36).slice(2, 5)}`,
          order: idx + 1,
          title: title || `第${idx + 1}镜`,
          prompt,
          trimSec,
          duration: dur,
          nodeId: '',
        };
      }).filter(s => s.prompt);
    };

    const lines = text.split('\n');

    // ===== 路径 A：检测到标准【1. ...】【2. ...】分区长脚本 =====
    const sections = [];
    let curSec = null;
    lines.forEach(line => {
      const t = line.trim();
      if (!t) return;
      if (bracketHeaderRe.test(t)) {
        if (curSec) sections.push(curSec);
        curSec = { title: t, lines: [] };
      } else {
        if (!curSec) curSec = { title: '', lines: [] };
        curSec.lines.push(t);
      }
    });
    if (curSec) sections.push(curSec);

    const namedSections = sections.filter(s => s.title);
    const shotSections = namedSections.filter(s => shotSectionTitleRe.test(s.title));
    if (shotSections.length) {
      // 提取音轨分区里的逐秒时间段拟音，便于自动并入对应镜头
      const audioByRange = new Map();
      const globalParts = [];
      sections.forEach(sec => {
        if (shotSections.includes(sec)) return;
        const bodyTxt = sec.lines.join('\n').trim();
        if (!bodyTxt && !sec.title) return;
        if (sec.title && audioSectionTitleRe.test(sec.title)) {
          sec.lines.forEach(l => {
            const m = l.match(/(\d+(?:\.\d+)?)\s*[-–—~～]\s*(\d+(?:\.\d+)?)\s*(?:s|sec|秒)[^:：]*[:：]\s*(.+)$/i);
            if (m) audioByRange.set(`${Number(m[1])}-${Number(m[2])}`, m[3].trim());
          });
        }
        globalParts.push(sec.title ? `${sec.title}\n${bodyTxt}` : bodyTxt);
      });

      const shotBlocks = [];
      const numberedShotRe = /^(?:[-*•]\s*)?\d+\s*(?:[.、)]|[:：](?!\d))\s*\S/;
      shotSections.forEach(sec => {
        const hasExp = sec.lines.some(l => explicitShotRe.test(l));
        const hasNum = !hasExp && sec.lines.some(l => numberedShotRe.test(l));
        let cur = [];
        sec.lines.forEach(l => {
          const isStart = hasExp ? explicitShotRe.test(l) : (hasNum ? numberedShotRe.test(l) : false);
          if (isStart && cur.length) {
            shotBlocks.push(cur.join('\n'));
            cur = [l];
          } else {
            cur.push(l);
          }
        });
        if (cur.length) shotBlocks.push(cur.join('\n'));
      });

      const shots = splitBlocksToShots(shotBlocks, audioByRange);
      if (shots.length) {
        return { globalTail: globalParts.join('\n\n').trim(), shots };
      }
    }

    // ===== 路径 B：无【分镜脚本】分区，按显式镜头标题 / 编号 / 段落智能切分 =====
    const hasExplicitShots = lines.some(l => explicitShotRe.test(l.trim()));
    // 注意：绝不把 `16:9` / `9:16` 当作编号标题（冒号后紧跟数字时不匹配）
    const numberedHeaderRe = /^(?:[-*•]\s*)?\d+\s*(?:[.、)]|[:：](?!\d))\s*\S/;
    const hasNumberedHeaders = !hasExplicitShots && lines.some(l => numberedHeaderRe.test(l.trim()));

    const blocks = [];
    if (hasExplicitShots) {
      let cur = [];
      lines.forEach(line => {
        const t = line.trim();
        if (!t) return;
        if ((explicitShotRe.test(t) || bracketHeaderRe.test(t)) && cur.length) {
          blocks.push(cur.join('\n'));
          cur = [t];
        } else {
          cur.push(t);
        }
      });
      if (cur.length) blocks.push(cur.join('\n'));
    } else if (hasNumberedHeaders) {
      let cur = [];
      lines.forEach(line => {
        const t = line.trim();
        if (!t) return;
        if ((numberedHeaderRe.test(t) || bracketHeaderRe.test(t)) && cur.length) {
          blocks.push(cur.join('\n'));
          cur = [t];
        } else {
          cur.push(t);
        }
      });
      if (cur.length) blocks.push(cur.join('\n'));
    } else {
      text.split(/\n{2,}/).forEach(b => {
        const t = b.trim();
        if (t) blocks.push(t);
      });
      if (blocks.length === 1 && lines.length >= 2) {
        blocks.length = 0;
        lines.forEach(l => { if (l.trim()) blocks.push(l.trim()); });
      }
      if (blocks.length === 1 && /[→➜]|->/.test(blocks[0])) {
        const parts = blocks[0].split(/\s*(?:→|➜|->)\s*/).map(x => x.trim()).filter(Boolean);
        if (parts.length >= 2) {
          blocks.length = 0;
          parts.forEach(p => blocks.push(p));
        }
      }
    }

    const globalParts = [];
    const shotBlocks = [];
    blocks.forEach(blk => {
      const firstLine = (blk.split('\n')[0] || '').trim();
      const isExplicit = explicitShotRe.test(firstLine);
      if (hasExplicitShots && !isExplicit) {
        // 明确存在“第X镜 / 镜头X”时，所有非镜头块统统归入全局设定，绝不混进分镜清单
        globalParts.push(blk.trim());
      } else if (!isExplicit && globalSpecRe.test(firstLine)) {
        globalParts.push(blk.trim());
      } else {
        shotBlocks.push(blk);
      }
    });

    const effectiveBlocks = shotBlocks.length ? shotBlocks : blocks;
    const globalTail = shotBlocks.length ? globalParts.join('\n\n').trim() : '';
    return { globalTail, shots: splitBlocksToShots(effectiveBlocks) };
  },

  /**
   * 统一的智能拆镜函数：优先调用后端 AI 智能拆镜（分离全局画风与镜头，支持顺延模式），
   * 若后端未重启(404)或外部 LLM 暂不可用，自动无缝降级到本地智能拆镜，绝不让制片台瘫痪！
   */
  async _smartParseScene(rawText, proj, { appendMode = false } = {}) {
    const cleaned = String(rawText || '').trim();
    if (!cleaned) return { ok: false, error: '请先输入你想要的场景或脚本' };

    const lastShot = proj.shots.length ? proj.shots[proj.shots.length - 1] : null;
    try {
      const res = await api('/admin/canvas/parse-script', {
        method: 'POST',
        body: JSON.stringify({
          script: cleaned,
          aspect_ratio: proj.aspectRatio,
          gen_duration: proj.genDuration,
          provider_id: $('psProvSel')?.value || '',
          model: $('psModelSel')?.value || '',
          continue_mode: Boolean(appendMode && proj.shots.length > 0),
          existing_tail: proj.globalTail || '',
          last_shot_summary: lastShot ? `${lastShot.title}：${(lastShot.prompt || '').slice(0, 260)}` : '',
        }),
      });
      const incoming = (res.shots || []).map((s, idx) => ({
        id: `sh_ai_${Date.now()}_${idx}_${Math.random().toString(36).slice(2, 5)}`,
        order: idx + 1,
        title: String(s.title || `第${idx + 1}镜`).slice(0, 40),
        prompt: String(s.prompt || '').trim(),
        trimSec: Number(s.trim_sec || 0),
        duration: Number(s.duration || 0),
        nodeId: '',
      })).filter(s => s.prompt);
      if (incoming.length) {
        return {
          ok: true,
          source: 'ai',
          aspectRatio: res.aspect_ratio || proj.aspectRatio,
          globalTail: String(res.global_tail || '').trim(),
          shots: incoming,
        };
      }
    } catch (e) {
      // 后端旧进程 404 或大模型超时/未配置时，自动平滑回退本地智能解析，同时温和提示
      const local = this.parseBatchScriptText(cleaned);
      if (local.shots.length) {
        const is404 = String(e.message || '').includes('404') || String(e.message || '').includes('Not Found');
        toast(
          is404
            ? '⚠️ 检测到本地后端尚未重启（新接口待生效），已自动用本地智能分镜继续执行！重启后端后即可开启 AI 拆镜'
            : `⚠️ AI 拆镜暂不可用（${e.message}），已自动切换本地智能分镜继续`,
          'warn'
        );
        return {
          ok: true,
          source: 'local',
          aspectRatio: proj.aspectRatio,
          globalTail: local.globalTail || '',
          shots: local.shots,
        };
      }
      return { ok: false, error: e.message || '拆镜失败' };
    }
    const local = this.parseBatchScriptText(cleaned);
    if (local.shots.length) {
      return { ok: true, source: 'local', aspectRatio: proj.aspectRatio, globalTail: local.globalTail, shots: local.shots };
    }
    return { ok: false, error: '未能从输入中解析出有效镜头' };
  },

  async _waitForBatchNodeDone(nodeId, boardId, myRunner = null) {
    let autoReplies = 0;
    while (true) {
      const runner = myRunner || this._batchRunner;
      if (!runner || runner.stopped || (myRunner && this._batchRunner !== myRunner) || this.boardId !== boardId || State.page !== 'canvas') {
        return { ok: false, stopped: true };
      }
      const n = this.nodes.find(x => x.id === nodeId);
      if (!n) return { ok: false, error: '节点已被移除' };
      if (n.status === 'completed' && n.filename) return { ok: true, node: n };
      if (n.status === 'failed') {
        // 如果 Muse 停在生成前发起了确认/选项（如“是否继续生成？/ 选 A 或 B”），自动确认续接，不卡死整批！
        if (n.needsInput && n.taskId && autoReplies < 2 && typeof this.replyNodeTask === 'function') {
          autoReplies += 1;
          const firstChoice = (Array.isArray(n.museChoices) && n.museChoices.length) ? n.museChoices[0] : '';
          this._batchRunner.phaseTxt = `自动确认 Muse 追问(${autoReplies})…`;
          this.renderBatchPill();
          await this.replyNodeTask(
            n.id,
            firstChoice,
            firstChoice ? '' : '确认按当前方案直接生成视频，无需再反问确认',
            true
          );
          await new Promise(r => setTimeout(r, 1800));
          continue;
        }
        return { ok: false, error: n.error || '生成失败', node: n };
      }
      this._batchRunner.phaseTxt = `${Math.max(5, Math.min(99, Number(n.progress || 10)))}%`;
      this.renderBatchPill();
      await new Promise(r => setTimeout(r, 1400));
    }
  },

  _findPrevCompletedShotNode(proj, currentOrder) {
    const prevShots = (proj.shots || [])
      .filter(s => Number(s.order || 0) < Number(currentOrder || 0))
      .sort((a, b) => Number(b.order || 0) - Number(a.order || 0));
    for (const s of prevShots) {
      const st = this._getBatchShotStatus(s);
      if (st.state === 'done' && st.node && st.node.filename) return st.node;
    }
    return null;
  },

  /**
   * 全部镜头拍完后自动离线无缝合片（直接生成「🎞 完整成片」卡片放到画布最右侧，不再需要手动点）
   */
  async _autoConcatBatchProject(proj, originBoardId) {
    const orderedPairs = (proj.shots || [])
      .slice()
      .sort((a, b) => Number(a.order || 0) - Number(b.order || 0))
      .map(s => {
        const st = this._getBatchShotStatus(s);
        return (st.state === 'done' && st.node && st.node.filename) ? { shot: s, node: st.node } : null;
      })
      .filter(Boolean);
    if (orderedPairs.length < 2) return null;

    const names = orderedPairs.map(p => p.node.filename);
    const clipTrims = orderedPairs.map(p => Number(p.shot.trimSec || p.node.trimSec || 0));
    const hasTrims = clipTrims.some(v => v > 0);
    const body = { names, trim_seam_sec: 0.12 };
    if (hasTrims) body.clip_trims = clipTrims;

    try {
      const r = await api('/admin/media/concat', {
        method: 'POST',
        body: JSON.stringify(body),
      });
      if (this.boardId !== originBoardId) return r;
      const lastNode = orderedPairs[orderedPairs.length - 1].node;
      const stepX = (this.DEFAULT_W || 320) + 56;
      const durSec = Number(r.duration_sec || 0);
      const mId = `n_bm_${Date.now()}_${Math.random().toString(36).slice(2, 5)}`;
      const mNode = {
        id: mId,
        kind: 'video',
        status: 'completed',
        progress: 100,
        isMerged: true,
        clipCount: orderedPairs.length,
        label: `完整成片 (${orderedPairs.length}镜)`,
        aspectRatio: lastNode.aspectRatio || proj.aspectRatio || '16:9',
        duration: durSec > 0 ? Math.round(durSec) : 0,
        x: Math.round((lastNode.x || 80) + stepX),
        y: Math.round(lastNode.y || 80),
        w: this.DEFAULT_W,
        prompt: `同对话连拍完整成片（共 ${orderedPairs.length} 镜${durSec > 0 ? ` · ${durSec.toFixed(1)}s` : ''}）`,
        filename: r.filename,
        url: r.url,
        threadId: lastNode.threadId || '',
        museThreadUrl: proj.museThreadUrl || lastNode.museThreadUrl || '',
        museAccountId: proj.museAccountId || lastNode.museAccountId || '',
        parentIds: orderedPairs.map(p => p.node.id),
      };
      this.pushHistory();
      this.nodes.push(mNode);
      orderedPairs.forEach((p, idx) => this.addEdge(p.node.id, mId, 'merge', `第${idx + 1}镜`));
      proj.mergedNodeId = mId;
      this._saveBatchProject(proj, originBoardId);
      this.selectedIds = new Set([mId]);
      this.renderAll();
      this.scheduleSave();
      this.fitView();
      toast(`🎉 全部 ${orderedPairs.length} 镜拍完并已自动合成完整成片（约 ${durSec > 0 ? durSec.toFixed(1) + ' 秒' : '已就绪'}）！`, 'ok');
      return mNode;
    } catch (e) {
      toast('全部镜头已生成完成，但自动合片失败（点顶部「🎞 合片」可手动合成）：' + e.message, 'warn');
      return null;
    }
  },

  async runBatchShots(shotsToRun, proj, { autoMerge = null } = {}) {
    if (!shotsToRun.length) return toast('当前没有待生成的镜头（可直接输入下一段场景点「⏭ 顺延接着拍」）', 'warn');
    if (proj.runMode === 'same_thread' && this._batchRunner && this._batchRunner.active) {
      return toast('当前已有同对话连拍正在运行，请等待完成或先点顶部「⏹ 暂停」', 'warn');
    }

    const originBoardId = this.boardId;
    const stepX = (this.DEFAULT_W || 320) + 56;
    const stepY = 390;
    const shouldAutoMerge = autoMerge !== null ? Boolean(autoMerge) : Boolean(proj.autoMergeAfter);

    // 尽量把新顺延的镜头紧接在上一镜的右侧排成整齐长条；如果是单镜重拍或全新开拍则自动避开既有节点重叠
    const firstOrder = Number(shotsToRun[0].order || 1);
    const anchorPrev = this._findPrevCompletedShotNode(proj, firstOrder);
    let startX = 80;
    let startY = 80;
    const isSingleReshoot = shotsToRun.length === 1 && Boolean(shotsToRun[0].nodeId);
    const oldShotNode = isSingleReshoot ? this.nodes.find(x => x.id === shotsToRun[0].nodeId) : null;
    if (oldShotNode) {
      startX = Math.round(oldShotNode.x || 80);
      startY = Math.round((oldShotNode.y || 80) + stepY);
    } else if (anchorPrev) {
      startX = Math.round((anchorPrev.x || 80) + stepX);
      startY = Math.round(anchorPrev.y || 80);
    } else if (this.nodes.length) {
      let maxY = 60;
      this.nodes.forEach(n => { if (Number(n.y || 0) > maxY) maxY = Number(n.y); });
      startY = Math.round(maxY + stepY);
    }
    // 防止单镜/续拍落点与已有节点重叠
    let guard = 0;
    while (guard < 20 && this.nodes.some(n => Math.abs((n.x || 0) - startX) < 120 && Math.abs((n.y || 0) - startY) < 120)) {
      startY += stepY;
      guard += 1;
    }

    const tail = (proj.globalTail || '').trim();
    const ratio = proj.aspectRatio || $('cvRatioSel')?.value || '16:9';
    const defaultDur = Number(proj.genDuration || $('cvDurSel')?.value || 10);

    // ===== 模式一：🧵 同对话线程全自动顺延连拍（最强前后一致） =====
    if (proj.runMode !== 'parallel') {
      const myRunner = {
        active: true,
        stopped: false,
        boardId: originBoardId,
        curIdx: 0,
        curOrder: shotsToRun[0].order,
        total: shotsToRun.length,
        phaseTxt: '准备中…',
      };
      this._batchRunner = myRunner;
      this.renderBatchPill();
      const lastOrd = shotsToRun[shotsToRun.length - 1].order;
      toast(
        `🧵 启动同对话自动连拍：第 ${firstOrder}–${lastOrd} 镜（共 ${shotsToRun.length} 镜，同一 Muse 对话顺延出片${shouldAutoMerge ? '，拍完自动合成' : ''}）`,
        'ok'
      );

      let completedCnt = 0;
      for (let colIdx = 0; colIdx < shotsToRun.length; colIdx++) {
        if (this._batchRunner !== myRunner || myRunner.stopped || this.boardId !== originBoardId || State.page !== 'canvas') {
          break;
        }
        const shot = shotsToRun[colIdx];
        myRunner.curIdx = colIdx + 1;
        myRunner.curOrder = shot.order;
        myRunner.phaseTxt = '提交中…';
        this.renderBatchPill();

        const fullPrompt = tail ? `${shot.prompt.trim()}\n${tail}` : shot.prompt.trim();
        const prevNode = proj.chainLastFrame ? this._findPrevCompletedShotNode(proj, shot.order) : null;
        const parents = prevNode ? [prevNode] : [];
        const editMode = prevNode ? 'extend_last_frame' : 'create';
        const shotDur = Number(shot.duration || 0) >= 5 ? Number(shot.duration) : defaultDur;

        this.pushHistory();
        const nId = `n_b_${Date.now()}_${colIdx}_${Math.random().toString(36).slice(2, 5)}`;
        const node = {
          id: nId,
          kind: 'video',
          status: 'queued',
          progress: 6,
          x: Math.round(startX + colIdx * stepX),
          y: startY,
          w: this.DEFAULT_W,
          label: shot.title || `第${shot.order}镜`,
          shotOrder: Number(shot.order || (colIdx + 1)),
          trimSec: Number(shot.trimSec || 0),
          prompt: fullPrompt,
          aspectRatio: ratio,
          duration: shotDur,
          editMode,
          autoConcat: false,
          parentIds: parents.map(p => p.id),
          taskId: '',
          threadId: prevNode?.threadId || '',
          museThreadUrl: proj.museThreadUrl || prevNode?.museThreadUrl || '',
          museAccountId: proj.museAccountId || prevNode?.museAccountId || '',
          filename: '',
          url: '',
          error: '',
        };
        this.nodes.push(node);
        shot.nodeId = nId;
        if (prevNode) {
          this.addEdge(prevNode.id, nId, 'extend', `顺延第${shot.order}镜`);
        }
        this._saveBatchProject(proj, originBoardId);
        this.selectedIds = new Set([nId]);
        this.renderAll();
        this.scheduleSave();
        if (colIdx === 0) this.fitView();

        await this._submitNodeTask(node, parents);
        const waitRes = await this._waitForBatchNodeDone(nId, originBoardId, myRunner);
        if (!waitRes.ok) {
          if (!waitRes.stopped) {
            toast(`⚠️ 第 ${shot.order} 镜暂停（${waitRes.error || '失败'}），可在顶部点「▶ 续拍剩余」断点接续`, 'warn');
          }
          break;
        }
        completedCnt += 1;
        // 锁定/刷新本项目绑定的 Muse 对话线程（单号满额自动换号后，自动更新为新号的新对话继续顺延）
        if (waitRes.node && waitRes.node.museThreadUrl) {
          proj.museThreadUrl = waitRes.node.museThreadUrl;
        }
        if (waitRes.node && waitRes.node.museAccountId) {
          proj.museAccountId = waitRes.node.museAccountId;
        }
        this._saveBatchProject(proj, originBoardId);
      }

      const wasStopped = Boolean(myRunner.stopped || this._batchRunner !== myRunner || this.boardId !== originBoardId);
      if (!wasStopped && completedCnt === shotsToRun.length && shouldAutoMerge) {
        if (this._batchRunner === myRunner) {
          myRunner.phaseTxt = '合成长片中…';
          this.renderBatchPill();
        }
        await this._autoConcatBatchProject(proj, originBoardId);
      } else if (!wasStopped && completedCnt === shotsToRun.length) {
        toast(`✓ 本次 ${completedCnt} 镜同对话连拍完成！随时可点「⏭ 顺延接着拍」或「🎞 合片」`, 'ok');
      }

      if (this._batchRunner === myRunner) {
        this._batchRunner = null;
        this.renderBatchPill();
      }
      return;
    }

    // ===== 模式二：🚀 多号并发极速拍（可选高级模式） =====
    this.pushHistory();
    const createdPairs = [];
    shotsToRun.forEach((shot, colIdx) => {
      const fullPrompt = tail ? `${shot.prompt.trim()}\n${tail}` : shot.prompt.trim();
      const shotDur = Number(shot.duration || 0) >= 5 ? Number(shot.duration) : defaultDur;
      const nId = `n_b_${Date.now()}_${colIdx}_${Math.random().toString(36).slice(2, 5)}`;
      const node = {
        id: nId,
        kind: 'video',
        status: 'queued',
        progress: 6,
        x: Math.round(startX + colIdx * stepX),
        y: startY,
        w: this.DEFAULT_W,
        label: shot.title || `第${shot.order}镜`,
        shotOrder: Number(shot.order || (colIdx + 1)),
        trimSec: Number(shot.trimSec || 0),
        prompt: fullPrompt,
        aspectRatio: ratio,
        duration: shotDur,
        editMode: 'create',
        autoConcat: false,
        parentIds: [],
        taskId: '',
        threadId: '',
        filename: '',
        url: '',
        error: '',
      };
      this.nodes.push(node);
      shot.nodeId = nId;
      createdPairs.push({ node, shot });
    });

    this._saveBatchProject(proj);
    this.selectedIds = new Set(createdPairs.map(x => x.node.id));
    this.renderAll();
    this.scheduleSave();
    this.fitView();

    const lastOrd = shotsToRun[shotsToRun.length - 1].order;
    toast(`🚀 正在多号并发派发第 ${firstOrder}–${lastOrd} 镜（共 ${shotsToRun.length} 镜）…`, 'ok');
    await Promise.all(createdPairs.map(({ node }) => this._submitNodeTask(node, [])));
    this.renderBatchPill();
  },

  async runNextBatchFromToolbar() {
    const proj = this._loadBatchProject();
    const st = this._batchProgressStats(proj);
    const todo = st.pendingShots.length ? st.pendingShots : st.failedShots;
    if (!todo.length) {
      return this.openBatchStudio(true);
    }
    await this.runBatchShots(todo, proj);
  },

  async mergeBatchProject() {
    const proj = this._loadBatchProject();
    const doneNodes = proj.shots
      .slice()
      .sort((a, b) => Number(a.order || 0) - Number(b.order || 0))
      .map(s => {
        const st = this._getBatchShotStatus(s);
        if (st.state === 'done' && st.node) {
          if (s.trimSec > 0 && !st.node.trimSec) st.node.trimSec = s.trimSec;
          return st.node;
        }
        return null;
      })
      .filter(Boolean);
    if (doneNodes.length < 2) {
      return toast('至少需要 2 个已出片镜头才能合成长片', 'warn');
    }
    this.selectedIds = new Set(doneNodes.map(n => n.id));
    this.syncSelectionDom();
    await this.mergeVideos();
  },

  openBatchStudio(focusExtend = false) {
    const originBoardId = this.boardId;
    const proj = this._loadBatchProject(originBoardId);
    const initSt = this._batchProgressStats(proj);
    const hasDoneAlready = initSt.done > 0;
    let modalClosed = false;
    let latestPersist = null;

    openModal({
      title: '🎬 全自动同对话制片台（交上场景 → 同对话顺延连拍一致 → 拍完自动合成）',
      wide: true,
      onClose: () => {
        modalClosed = true;
        if (typeof latestPersist === 'function') latestPersist();
      },
      body: `
        <div class="cv-batch-top">
          <div class="cv-batch-summary" id="cvBatchSummary"></div>
          <div class="cv-batch-cfg">
            <label>画幅
              <select id="cvBatchRatioSel" class="cv-mini-sel">
                <option value="16:9">16:9 横屏</option>
                <option value="9:16">9:16 竖屏</option>
                <option value="1:1">1:1 方形</option>
                <option value="4:3">4:3</option>
                <option value="3:4">3:4</option>
              </select>
            </label>
            <label>单镜时长
              <select id="cvBatchDurSel" class="cv-mini-sel">
                <option value="10">10 秒</option>
                <option value="8">8 秒</option>
                <option value="5">5 秒</option>
              </select>
            </label>
            <label>模式
              <select id="cvBatchRunModeSel" class="cv-mini-sel">
                <option value="same_thread">🧵 同对话连拍一致（推荐）</option>
                <option value="parallel">🚀 多号并发极速拍</option>
              </select>
            </label>
          </div>
        </div>

        <div class="cv-batch-thread-bar">
          <div class="cv-batch-thread-left">
            <label id="cvBatchChainWrap" class="cv-batch-chk" title="开启后在同对话线程基础上，还会自动携带上一镜尾帧顺延拍摄，角色、光影与动作衔接最稳">
              <input type="checkbox" id="cvBatchChainChk"> ⏭ 尾帧顺延衔接（强一致）
            </label>
            <label class="cv-batch-chk" title="全部镜头生成完成后自动裁去接缝 0.12s 合成完整成片，直接放到画布上">
              <input type="checkbox" id="cvBatchAutoMergeChk"> 🎞 拍完自动合成成片
            </label>
          </div>
          <div class="cv-batch-thread-status" id="cvBatchThreadStatus"></div>
        </div>

        <div class="cv-batch-import-box">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;margin-bottom:5px;flex-wrap:wrap">
            <span style="font-size:12px;font-weight:700;color:var(--text-1)">${hasDoneAlready ? '⏭ 交上想要「顺延接着拍」的下一段场景，或新剧本（直接点右下角蓝色主按钮即可开拍）：' : '📝 把你想要的场景、故事要求或完整剧本直接贴这里（点右下角蓝色按钮一键自动拆镜 + 同对话连拍 + 合成）：'}</span>
            <span style="display:inline-flex;gap:5px;flex-wrap:wrap">
              <button type="button" class="btn-ghost btn-xs" id="cvBatchPreviewParseBtn" title="按上方最新文本重新拆镜覆盖清单，先预览微调再开拍">🤖 重新拆镜预览</button>
              <button type="button" class="btn-ghost btn-xs" id="cvBatchAppendParseBtn" title="把上方新场景顺延追加到当前分镜清单末尾">＋ 顺延追加拆镜</button>
              <button type="button" class="btn-ghost btn-xs" id="cvBatchImportDirectorBtn" title="直接把右侧 AI 导演最近生成的提示词卡片导入">🎬 导入导演卡片</button>
            </span>
          </div>
          <textarea id="cvBatchRawScript" class="cv-batch-textarea" rows="4" placeholder="${hasDoneAlready
            ? '例如（顺延接着拍）：主角推开吱呀作响的木门走进雨夜茶馆，抖落斗笠上的雨水，坐下给自己倒了一杯热茶，窗外闪电划过…'
            : '直接写场景或贴完整剧本都行！例如：\n拍一个 30 秒雨夜古镇武侠短片：第一段屋檐暴雨落下，戴斗笠剑客缓步走入青石巷；第二段拐角遇到黑衣人拔刀对峙，刀锋反光；第三段一招交锋后收刀转身走进雨雾深处。\n（也可以直接贴带【1. 画幅硬锁】【2. 胶片调色】的专业长脚本，会自动剥离全局规则！）'}">${esc(focusExtend ? '' : (proj.rawDraft || ''))}</textarea>
        </div>

        <details id="cvBatchDetails" ${proj.shots.length ? 'open' : ''} style="margin-bottom:4px">
          <summary style="cursor:pointer;font-size:11.5px;font-weight:700;color:var(--text-2);user-select:none;margin-bottom:6px">
            🎬 分镜明细与全局画风尾巴（共 <span id="cvBatchShotCnt">${proj.shots.length}</span> 镜 · 可展开微调、单镜重拍或改裁剪秒数）
          </summary>
          <div style="margin-bottom:8px">
            <label style="display:block;font-size:11px;font-weight:600;color:var(--text-2);margin-bottom:3px">🎨 全局画风 / 角色硬锁尾巴（每镜自动携带，确保前后画风、人物与光影一致）：</label>
            <textarea id="cvBatchTailIn" rows="2" class="cv-batch-tail-in" placeholder="自动拆镜时会自动提炼填入，也可手动补充角色外貌、胶片质感与色调要求…">${esc(proj.globalTail || '')}</textarea>
          </div>
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:5px;gap:6px;flex-wrap:wrap">
            <span style="font-size:11px;color:var(--text-3)">每镜均可修改文案、调整顺序、填裁剪秒数或单镜重拍</span>
            <span style="display:inline-flex;gap:5px">
              <button type="button" class="btn-ghost btn-xs" id="cvBatchAddOneBtn">＋ 新增一镜</button>
              <button type="button" class="btn-ghost btn-xs danger" id="cvBatchClearAllBtn">🗑 清空重置</button>
            </span>
          </div>
          <div class="cv-batch-list" id="cvBatchShotList"></div>
        </details>`,
      footer: `
        <button type="button" class="btn-ghost" data-no>关闭</button>
        <button type="button" class="btn-ghost" id="cvBatchMergeAllBtn">🎞 手动时间轴合片</button>
        <button type="button" class="btn-ghost" id="cvBatchExtendRunBtn" hidden>⏭ 顺延接着拍并合成</button>
        <button type="button" class="btn-primary" id="cvBatchMainGoBtn">🚀 一键自动拆镜 · 同对话连拍并合成</button>`,
      onMount: (ov, closeFn) => {
        const ratioSel = ov.querySelector('#cvBatchRatioSel');
        const durSel = ov.querySelector('#cvBatchDurSel');
        const modeSel = ov.querySelector('#cvBatchRunModeSel');
        const chainChk = ov.querySelector('#cvBatchChainChk');
        const chainWrap = ov.querySelector('#cvBatchChainWrap');
        const autoMergeChk = ov.querySelector('#cvBatchAutoMergeChk');
        const tailIn = ov.querySelector('#cvBatchTailIn');
        const rawIn = ov.querySelector('#cvBatchRawScript');
        if (ratioSel) ratioSel.value = proj.aspectRatio || '16:9';
        if (durSel) durSel.value = String(proj.genDuration || 10);
        if (modeSel) modeSel.value = proj.runMode || 'same_thread';
        if (chainChk) chainChk.checked = Boolean(proj.chainLastFrame);
        if (autoMergeChk) autoMergeChk.checked = Boolean(proj.autoMergeAfter);
        if (focusExtend && rawIn) setTimeout(() => rawIn.focus(), 60);

        const persist = () => {
          proj.aspectRatio = ratioSel?.value || '16:9';
          proj.genDuration = Number(durSel?.value || 10);
          proj.runMode = modeSel?.value === 'parallel' ? 'parallel' : 'same_thread';
          proj.chainLastFrame = Boolean(chainChk?.checked);
          proj.autoMergeAfter = Boolean(autoMergeChk?.checked);
          proj.globalTail = (tailIn?.value || '').trim();
          proj.rawDraft = (rawIn?.value || '').trim();
          proj.shots.forEach((s, idx) => { s.order = idx + 1; });
          this._saveBatchProject(proj, originBoardId);
        };
        latestPersist = persist;

        const renderThreadStatus = () => {
          const isSame = proj.runMode === 'same_thread';
          if (chainWrap) chainWrap.style.display = isSame ? 'inline-flex' : 'none';
          if (autoMergeChk) {
            autoMergeChk.disabled = !isSame;
            const lbl = autoMergeChk.closest('label');
            if (lbl) lbl.style.opacity = isSame ? '1' : '0.45';
          }
          const tsEl = ov.querySelector('#cvBatchThreadStatus');
          if (!tsEl) return;
          if (!isSame) {
            tsEl.innerHTML = '<span class="cv-batch-thread-hint">多号并发模式：每镜独立分配账号同时跑（拍完后请点「🎞 手动时间轴合片」）</span>';
            return;
          }
          if (proj.museThreadUrl) {
            tsEl.innerHTML = `
              <span class="cv-batch-thread-bound" title="${esc(proj.museThreadUrl)}">🟢 已绑定同一 Muse 对话（顺延自动延续）</span>
              <button type="button" class="btn-ghost btn-xs" id="cvBatchResetThreadBtn" title="解绑当前对话，从全新 Muse 对话开拍">🔄 换新对话</button>`;
            tsEl.querySelector('#cvBatchResetThreadBtn')?.addEventListener('click', () => {
              proj.museThreadUrl = '';
              proj.museAccountId = '';
              persist();
              renderThreadStatus();
              toast('已切换为新对话，下一镜起将开启全新 Muse 对话线程', 'ok');
            });
          } else {
            tsEl.innerHTML = '<span class="cv-batch-thread-hint">🧵 第 1 镜生成后自动锁定同一 Muse 对话，全程顺延前后一致</span>';
          }
        };

        const renderList = () => {
          persist();
          renderThreadStatus();
          const st = this._batchProgressStats(proj);
          const cntEl = ov.querySelector('#cvBatchShotCnt');
          if (cntEl) cntEl.textContent = String(st.total);

          const sumEl = ov.querySelector('#cvBatchSummary');
          if (sumEl) {
            if (!st.total) {
              sumEl.innerHTML = '贴上你的场景或剧本，点下方 <b>🚀 一键全自动生成并合成</b> 即可全程自动跑完';
            } else {
              const totalTrim = proj.shots.reduce((acc, s) => acc + (Number(s.trimSec) > 0 ? Number(s.trimSec) : (Number(s.duration) || proj.genDuration)), 0);
              sumEl.innerHTML = `共 <b>${st.total}</b> 镜 · 已出片 <b style="color:#059669">${st.done}</b> · 生成中 <b>${st.running}</b> · 失败 <b style="color:#dc2626">${st.failed}</b> · 待拍 <b>${st.pending}</b>（约 <b>${totalTrim.toFixed(1)}s</b>）`;
            }
          }

          const rawVal = (rawIn?.value || '').trim();
          const mainBtn = ov.querySelector('#cvBatchMainGoBtn');
          const extBtn = ov.querySelector('#cvBatchExtendRunBtn');
          if (mainBtn) {
            if (st.pending > 0 || st.failed > 0) {
              const todoCnt = st.pending > 0 ? st.pending : st.failed;
              mainBtn.textContent = st.pending > 0
                ? `🚀 开始连拍全部 ${todoCnt} 镜${proj.autoMergeAfter ? '并自动合成' : ''}`
                : `↻ 重拍失败的 ${todoCnt} 镜${proj.autoMergeAfter ? '并自动合成' : ''}`;
            } else if (st.done > 0) {
              mainBtn.textContent = rawVal
                ? `⏭ 顺延生成新场景${proj.autoMergeAfter ? '并重新合成' : ''}`
                : '⏭ 输入顺延场景即可接着拍';
            } else {
              mainBtn.textContent = `🚀 一键自动拆镜 · 同对话连拍${proj.autoMergeAfter ? '并合成' : ''}`;
            }
          }
          if (extBtn) {
            const showExt = st.done > 0 && (st.pending > 0 || st.failed > 0) && Boolean(rawVal);
            extBtn.hidden = !showExt;
          }

          const mergeBtn = ov.querySelector('#cvBatchMergeAllBtn');
          if (mergeBtn) {
            mergeBtn.disabled = st.done < 2;
            mergeBtn.textContent = `🎞 时间轴合片 (${st.done}镜)`;
          }

          const listEl = ov.querySelector('#cvBatchShotList');
          if (!listEl) return;
          if (!proj.shots.length) {
            listEl.innerHTML = '<div class="hint" style="padding:14px;text-align:center">还没有拆出分镜——直接在上框贴场景点「🚀 一键自动拆镜 · 同对话连拍并合成」，会自动拆镜并立刻开拍！</div>';
            return;
          }
          listEl.innerHTML = proj.shots.map((s, idx) => {
            const stInfo = this._getBatchShotStatus(s);
            const stCls = stInfo.state;
            return `
              <div class="cv-batch-row is-${stCls}">
                <span class="cv-merge-idx">#${idx + 1}</span>
                <div class="cv-batch-row-main">
                  <div class="cv-batch-row-top">
                    <input type="text" class="cv-batch-title-in" data-b-title="${idx}" value="${esc(s.title)}" placeholder="镜头名称">
                    <span class="cv-batch-status is-${stCls}">${esc(stInfo.label)}</span>
                    <label class="cv-batch-trim-lbl" title="合成时裁剪到目标秒数（留空保留全长）">
                      裁至 <input type="number" class="cv-batch-trim-in" data-b-trim="${idx}" min="0" max="60" step="0.5" value="${s.trimSec || ''}" placeholder="全长">s
                    </label>
                    <div class="cv-merge-ops">
                      <button type="button" data-b-run="${idx}" title="单独拍或重拍这一镜">${stInfo.state === 'pending' ? '▶ 拍' : '↻ 重拍'}</button>
                      <button type="button" data-b-up="${idx}" ${idx === 0 ? 'disabled' : ''}>↑</button>
                      <button type="button" data-b-dn="${idx}" ${idx === proj.shots.length - 1 ? 'disabled' : ''}>↓</button>
                      <button type="button" class="danger" data-b-del="${idx}">×</button>
                    </div>
                  </div>
                  <textarea class="cv-batch-prompt-in" data-b-prompt="${idx}" rows="2" placeholder="镜头画面、动作与运镜描述…">${esc(s.prompt)}</textarea>
                </div>
              </div>`;
          }).join('');

          listEl.querySelectorAll('[data-b-title]').forEach(el => {
            el.onchange = () => { proj.shots[Number(el.dataset.bTitle)].title = el.value.trim(); persist(); };
          });
          listEl.querySelectorAll('[data-b-prompt]').forEach(el => {
            el.onchange = () => { proj.shots[Number(el.dataset.bPrompt)].prompt = el.value.trim(); persist(); };
          });
          listEl.querySelectorAll('[data-b-trim]').forEach(el => {
            el.onchange = () => {
              const v = Number(el.value || 0);
              proj.shots[Number(el.dataset.bTrim)].trimSec = (Number.isFinite(v) && v > 0) ? Math.round(v * 10) / 10 : 0;
              renderList();
            };
          });
          listEl.querySelectorAll('[data-b-up]').forEach(b => {
            b.onclick = () => {
              const i = Number(b.dataset.bUp);
              if (i > 0) { [proj.shots[i - 1], proj.shots[i]] = [proj.shots[i], proj.shots[i - 1]]; renderList(); }
            };
          });
          listEl.querySelectorAll('[data-b-dn]').forEach(b => {
            b.onclick = () => {
              const i = Number(b.dataset.bDn);
              if (i < proj.shots.length - 1) { [proj.shots[i + 1], proj.shots[i]] = [proj.shots[i], proj.shots[i + 1]]; renderList(); }
            };
          });
          listEl.querySelectorAll('[data-b-del]').forEach(b => {
            b.onclick = () => { proj.shots.splice(Number(b.dataset.bDel), 1); renderList(); };
          });
          listEl.querySelectorAll('[data-b-run]').forEach(b => {
            b.onclick = async () => {
              const s = proj.shots[Number(b.dataset.bRun)];
              if (!s || !s.prompt.trim()) return toast('请先填写该镜头提示词', 'warn');
              persist();
              closeFn();
              await this.runBatchShots([s], proj, { autoMerge: false });
            };
          });
        };

        const applyParsedShots = (parsed, appendMode) => {
          if (parsed.globalTail) {
            if (appendMode && proj.globalTail) {
              if (!proj.globalTail.includes(parsed.globalTail.slice(0, 20))) {
                proj.globalTail = `${proj.globalTail}\n${parsed.globalTail}`;
              }
            } else {
              proj.globalTail = parsed.globalTail;
            }
            if (tailIn) tailIn.value = proj.globalTail;
          }
          if (parsed.aspectRatio && !appendMode && ratioSel) {
            proj.aspectRatio = parsed.aspectRatio;
            ratioSel.value = parsed.aspectRatio;
          }
          let added = [];
          if (appendMode) {
            const base = proj.shots.length;
            const remain = Math.max(0, 50 - base);
            added = parsed.shots.slice(0, remain).map((s, i) => ({ ...s, order: base + i + 1 }));
            proj.shots = [...proj.shots, ...added];
          } else {
            added = parsed.shots.slice(0, 50).map((s, i) => ({ ...s, order: i + 1 }));
            proj.shots = added;
          }
          const det = ov.querySelector('#cvBatchDetails');
          if (det) det.open = true;
          renderList();
          return added;
        };

        ratioSel?.addEventListener('change', renderList);
        durSel?.addEventListener('change', renderList);
        modeSel?.addEventListener('change', renderList);
        chainChk?.addEventListener('change', renderList);
        autoMergeChk?.addEventListener('change', renderList);
        tailIn?.addEventListener('change', persist);
        rawIn?.addEventListener('input', () => {
          const st = this._batchProgressStats(proj);
          const rawVal = (rawIn.value || '').trim();
          const mainBtn = ov.querySelector('#cvBatchMainGoBtn');
          if (mainBtn && st.done > 0 && st.pending === 0 && st.failed === 0) {
            mainBtn.textContent = rawVal
              ? `⏭ 顺延生成新场景${proj.autoMergeAfter ? '并重新合成' : ''}`
              : '⏭ 输入顺延场景即可接着拍';
          }
          const extBtn = ov.querySelector('#cvBatchExtendRunBtn');
          if (extBtn) extBtn.hidden = !(st.done > 0 && (st.pending > 0 || st.failed > 0) && Boolean(rawVal));
        });

        const runPreviewParse = async (appendMode) => {
          const rawText = (rawIn?.value || '').trim();
          if (!rawText) return toast('请先在上方输入框粘贴场景或脚本', 'warn');
          const btn = ov.querySelector(appendMode ? '#cvBatchAppendParseBtn' : '#cvBatchPreviewParseBtn');
          const orig = btn.textContent;
          btn.disabled = true;
          btn.textContent = '🤖 拆镜中…';
          try {
            persist();
            const parsed = await this._smartParseScene(rawText, proj, { appendMode });
            if (modalClosed || !ov.isConnected || this.boardId !== originBoardId) return;
            if (!parsed.ok) return toast(parsed.error || '拆镜失败', 'bad');
            const added = applyParsedShots(parsed, appendMode);
            toast(
              appendMode
                ? `✓ 已顺延追加 ${added.length} 个镜头（当前共 ${proj.shots.length} 镜）`
                : `✓ 已精准拆出 ${added.length} 个镜头（全局画幅/胶片/规则/黑名单已自动归入通用尾巴）`,
              'ok'
            );
          } finally {
            btn.disabled = false;
            btn.textContent = orig;
          }
        };
        ov.querySelector('#cvBatchPreviewParseBtn')?.addEventListener('click', () => runPreviewParse(false));
        ov.querySelector('#cvBatchAppendParseBtn')?.addEventListener('click', () => runPreviewParse(true));

        ov.querySelector('#cvBatchImportDirectorBtn')?.addEventListener('click', () => {
          const cards = (typeof PromptStudio !== 'undefined' && Array.isArray(PromptStudio._lastCardStore))
            ? PromptStudio._lastCardStore.filter(c => c && c.prompt)
            : [];
          if (!cards.length) return toast('AI 导演当前对话里暂无已生成的提示词卡片', 'warn');
          const base = proj.shots.length;
          cards.forEach((c, i) => {
            proj.shots.push({
              id: `sh_ps_${Date.now()}_${i}`,
              order: base + i + 1,
              title: (c.title || `第${base + i + 1}镜`).slice(0, 36),
              prompt: c.prompt,
              trimSec: 0,
              duration: Number(c.duration || 0),
              nodeId: '',
            });
          });
          proj.shots = proj.shots.slice(0, 50);
          const det = ov.querySelector('#cvBatchDetails');
          if (det) det.open = true;
          renderList();
          toast(`✓ 已导入 AI 导演的 ${cards.length} 张分镜卡片`, 'ok');
        });

        ov.querySelector('#cvBatchAddOneBtn')?.addEventListener('click', () => {
          if (proj.shots.length >= 50) return toast('单个项目最多支持 50 个镜头', 'warn');
          const idx = proj.shots.length + 1;
          proj.shots.push({
            id: `sh_${Date.now()}_${idx}`,
            order: idx,
            title: `第${idx}镜`,
            prompt: '',
            trimSec: 0,
            duration: 0,
            nodeId: '',
          });
          renderList();
          const listEl = ov.querySelector('#cvBatchShotList');
          if (listEl) listEl.scrollTop = listEl.scrollHeight;
        });

        ov.querySelector('#cvBatchClearAllBtn')?.addEventListener('click', () => {
          proj.shots = [];
          proj.globalTail = '';
          proj.rawDraft = '';
          proj.museThreadUrl = '';
          proj.museAccountId = '';
          if (tailIn) tailIn.value = '';
          if (rawIn) rawIn.value = '';
          renderList();
          toast('已清空重置制片项目（画布上已生成的视频不受影响）', 'ok');
        });

        ov.querySelector('[data-no]').onclick = () => { persist(); closeFn(); };
        ov.querySelector('#cvBatchMergeAllBtn')?.addEventListener('click', async () => {
          persist();
          closeFn();
          await this.mergeBatchProject();
        });

        // 顺延追加并开拍
        const doExtendAndRun = async (btnEl) => {
          const rawText = (rawIn?.value || '').trim();
          if (!rawText) {
            rawIn?.focus();
            return toast('请先在输入框写下想要顺延接着拍的下一段场景', 'warn');
          }
          const orig = btnEl.textContent;
          btnEl.disabled = true;
          btnEl.textContent = '🤖 正在顺延拆镜…';
          try {
            persist();
            const parsed = await this._smartParseScene(rawText, proj, { appendMode: true });
            if (modalClosed || !ov.isConnected || this.boardId !== originBoardId) return;
            if (!parsed.ok) return toast(parsed.error || '拆镜失败', 'bad');
            const added = applyParsedShots(parsed, true);
            if (!added.length) return toast('当前项目已达 50 镜上限，无法继续追加', 'warn');
            proj.rawDraft = '';
            if (rawIn) rawIn.value = '';
            persist();
            closeFn();
            await this.runBatchShots(added, proj);
          } finally {
            btnEl.disabled = false;
            btnEl.textContent = orig;
          }
        };

        ov.querySelector('#cvBatchExtendRunBtn')?.addEventListener('click', (ev) => doExtendAndRun(ev.currentTarget));

        // 唯一主按钮：智能判断「一键拆镜开拍 / 续拍剩余 / 顺延新场景」
        ov.querySelector('#cvBatchMainGoBtn')?.addEventListener('click', async (ev) => {
          const btn = ev.currentTarget;
          persist();
          const st = this._batchProgressStats(proj);
          const rawText = (rawIn?.value || '').trim();

          // 情况 1：已经有待拍或失败的镜头 → 按镜头序号合并 pending + failed 一起连拍并合成
          if (st.pending > 0 || st.failed > 0) {
            const todo = [...st.pendingShots, ...st.failedShots]
              .sort((a, b) => Number(a.order || 0) - Number(b.order || 0))
              .filter(s => s.prompt && s.prompt.trim());
            if (!todo.length) return toast('待拍镜头提示词不能为空', 'warn');
            closeFn();
            await this.runBatchShots(todo, proj);
            return;
          }

          // 情况 2：已有拍完的镜头且用户输入了新场景 → 直接顺延追加并在原对话里接着拍并重新合成
          if (st.done > 0) {
            await doExtendAndRun(btn);
            return;
          }

          // 情况 3：全新项目 → 自动拆镜 + 立刻全自动同对话连拍 + 拍完自动合成！
          if (!rawText) {
            rawIn?.focus();
            return toast('请先在上方输入框粘贴你想要的场景或脚本', 'warn');
          }
          const orig = btn.textContent;
          btn.disabled = true;
          btn.textContent = '🤖 正在智能拆镜并准备开拍…';
          try {
            const parsed = await this._smartParseScene(rawText, proj, { appendMode: false });
            if (modalClosed || !ov.isConnected || this.boardId !== originBoardId) return;
            if (!parsed.ok) return toast(parsed.error || '拆镜失败', 'bad');
            const added = applyParsedShots(parsed, false);
            proj.rawDraft = '';
            if (rawIn) rawIn.value = '';
            persist();
            closeFn();
            await this.runBatchShots(added, proj);
          } finally {
            btn.disabled = false;
            btn.textContent = orig;
          }
        });

        renderList();
      },
    });
  },
});
