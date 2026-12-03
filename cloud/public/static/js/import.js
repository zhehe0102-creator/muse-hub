/* ============================================
   Import - 快速登录、历史迁移与 8 种格式导入
   ============================================ */

const Import = {

  async onShow() {
    try {
      const d = await api('/admin/status');
      State.legacySources = d.legacy_sources || [];
    } catch (e) {}
    const hint = $('legacyHint');
    const btn = $('btnLegacyImport');
    if (!hint || !btn) return;
    if (State.legacySources && State.legacySources.length) {
      const total = State.legacySources.reduce((s, x) => s + (x.count || 0), 0);
      const names = State.legacySources.flatMap(x => x.labels || []).slice(0, 5).join('、');
      hint.innerHTML = `检测到 <b>${total} 个</b>已有账号（${esc(names)}），点击即可只读迁移过来（不改动原盘文件）`;
      btn.disabled = false;
    } else {
      hint.textContent = '未检测到外置盘或本地历史 accounts.json（如有备份文件可使用「备份恢复」）';
    }
  },

  async importLegacy() {
    try {
      const r = await api('/admin/import/legacy', { method: 'POST', body: JSON.stringify({}) });
      this.showResult(r, '历史项目迁移');
      toast(`✓ 迁移成功 ${r.count} 个账号${r.skipped_count ? `，跳过 ${r.skipped_count} 个重复` : ''}`, 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('迁移失败：' + e.message, 'warn');
    }
  },

  /* ===== 免登录建档 / 卡密整理 ===== */
  openCardImport() {
    let tab = 'batch';
    let previewData = null;

    openModal({
      title: '免登录建档 / 智能卡密整理',
      wide: true,
      body: `
        <div class="hint mb-3">
          仅登记账号信息（<b>不打开浏览器、不触发登录、不消耗额度</b>）。支持混合粘贴「邮箱 + 收验证码链接」「邮箱 + 密码 + 2FA密钥 + 长教程」等格式，自动提取有效信息并按邮箱去重。
        </div>
        <div class="seg mb-3" id="cardModeSeg">
          <button type="button" class="on" data-tab="batch">批量智能粘贴</button>
          <button type="button" data-tab="single">单条手工录入</button>
        </div>

        <div id="cardBatchPane">
          <textarea id="cardPasteInput" class="paste-area" style="min-height:170px" placeholder="可直接粘贴任意混合格式，例如：
user1@example.com----https://mail.example.com/inbox/abc123
user2@example.com----密码：MyPass123----2FA密钥：ABCD1234EFGH5678----2FA取码网址：https://2fa.live----【登录必看保姆级教程...】
邮箱：user3@example.com
接码链接：https://mail.example.com/code/xyz"></textarea>
          <div class="form-row mt-2">
            <div class="form-group">
              <label>统一备注（可选）</label>
              <input type="text" id="cardBatchRemark" placeholder="例如：12月新购批次">
            </div>
            <div class="form-group" style="display:flex;align-items:flex-end;padding-bottom:6px">
              <label style="display:flex;align-items:center;gap:8px;cursor:pointer;margin:0">
                <input type="checkbox" id="cardOverwrite" style="width:auto">
                <span>同邮箱已存在时覆盖更新信息</span>
              </label>
            </div>
          </div>
          <div id="cardPreviewMeta" class="mt-2"></div>
          <div id="cardPreviewList" class="mt-2"></div>
        </div>

        <div id="cardSinglePane" hidden>
          <div class="form-row">
            <div class="form-group">
              <label>登录邮箱</label>
              <input type="text" id="csEmail" placeholder="name@example.com">
            </div>
            <div class="form-group">
              <label>显示名称（可选，留空自动用邮箱）</label>
              <input type="text" id="csLabel" placeholder="例如：主力接码号1">
            </div>
          </div>
          <div class="form-row mt-2">
            <div class="form-group">
              <label>登录方式</label>
              <select id="csType">
                <option value="email_otp">邮箱 + 收验证码链接</option>
                <option value="password_2fa">邮箱 + 密码 + 2FA密钥</option>
                <option value="password_otp">邮箱 + 密码 + 收验证码链接</option>
                <option value="password">仅邮箱 + 密码</option>
              </select>
            </div>
            <div class="form-group">
              <label>建议节点（可选）</label>
              <input type="text" id="csRegion" placeholder="例如：JP / US">
            </div>
          </div>
          <div class="form-group mt-2">
            <label>收验证码 / 接码链接</label>
            <input type="text" id="csVerifyUrl" placeholder="https://...">
          </div>
          <div class="form-row mt-2">
            <div class="form-group">
              <label>登录密码（可选）</label>
              <input type="text" id="csPassword" placeholder="可选">
            </div>
            <div class="form-group">
              <label>2FA 密钥（可选，Base32）</label>
              <input type="text" id="csTotp" placeholder="例如 16 位大写字母数字">
            </div>
          </div>
          <div class="form-row mt-2">
            <div class="form-group">
              <label>独立代理（可选）</label>
              <input type="text" id="csProxy" placeholder="socks5://user:pass@host:1080">
            </div>
            <div class="form-group">
              <label>备注（可选）</label>
              <input type="text" id="csRemark" placeholder="用途或来源">
            </div>
          </div>
        </div>`,
      footer: `
        <button class="btn-ghost" data-cancel>取消</button>
        <button class="btn-primary" data-ok disabled>确认入库（暂不登录）</button>`,
      onMount(ov, closeFn) {
        const seg = ov.querySelector('#cardModeSeg');
        const batchPane = ov.querySelector('#cardBatchPane');
        const singlePane = ov.querySelector('#cardSinglePane');
        const pasteInput = ov.querySelector('#cardPasteInput');
        const metaBox = ov.querySelector('#cardPreviewMeta');
        const listBox = ov.querySelector('#cardPreviewList');
        const okBtn = ov.querySelector('[data-ok]');
        let timer = null;

        const updateOkState = () => {
          if (tab === 'single') {
            const em = ov.querySelector('#csEmail').value.trim();
            const vu = ov.querySelector('#csVerifyUrl').value.trim();
            const pw = ov.querySelector('#csPassword').value;
            okBtn.disabled = !(em || vu || pw);
          } else {
            okBtn.disabled = !(previewData && previewData.count > 0);
          }
        };

        seg.onclick = (e) => {
          const btn = e.target.closest('button[data-tab]');
          if (!btn) return;
          tab = btn.dataset.tab;
          $$('button', seg).forEach(b => b.classList.toggle('on', b === btn));
          batchPane.hidden = tab !== 'batch';
          singlePane.hidden = tab !== 'single';
          updateOkState();
        };

        ['#csEmail', '#csVerifyUrl', '#csPassword'].forEach(sel => {
          ov.querySelector(sel).oninput = updateOkState;
        });

        const runPreview = async () => {
          const content = pasteInput.value.trim();
          if (!content) {
            previewData = null;
            metaBox.innerHTML = '';
            listBox.innerHTML = '';
            updateOkState();
            return;
          }
          try {
            const d = await api('/admin/accounts/cards/preview', {
              method: 'POST',
              body: JSON.stringify({ content }),
            });
            previewData = d;
            metaBox.innerHTML = d.count
              ? `<div class="format-hint">识别出 <b>${d.count}</b> 个账号 · ${esc(d.format_hint)}${d.skipped_count ? ` · 忽略 ${d.skipped_count} 条` : ''}</div>`
              : `<div class="format-hint" style="background:rgba(239,68,68,.12);color:#b91c1c">未识别出有效邮箱、密码或接码链接</div>`;

            listBox.innerHTML = d.entries.length ? ('<div class="preview-list">' + d.entries.map(item => `
              <div class="preview-item">
                <div class="preview-head">
                  <span class="preview-label">${esc(item.email || item.label)}</span>
                  <div style="display:flex;gap:4px;flex-wrap:wrap">
                    <span class="badge info">${esc(item.login_type_label)}</span>
                    ${item.region_hint ? `<span class="badge warn">${esc(item.region_hint)}节点</span>` : ''}
                    ${item.exists ? '<span class="badge warn">邮箱已存在</span>' : '<span class="badge ok">新账号</span>'}
                  </div>
                </div>
                <div class="text-muted" style="font-size:11.5px;display:flex;flex-wrap:wrap;gap:10px">
                  ${item.has_password ? `<span>密码：<code>${esc(item.password_masked)}</code></span>` : ''}
                  ${item.has_totp ? `<span>2FA：<code>${item.totp_valid ? '实时码 ' + esc(item.totp_code) : '密钥待校验'}</code></span>` : ''}
                  ${item.verify_url ? `<span class="mono" style="word-break:break-all">接码：${esc(item.verify_url)}</span>` : ''}
                  ${item.login_notes ? `<span>要点：${esc(item.login_notes)}</span>` : ''}
                </div>
              </div>`).join('') + '</div>') : '';
            updateOkState();
          } catch (e) {
            previewData = null;
            metaBox.innerHTML = `<div class="format-hint" style="background:rgba(239,68,68,.12);color:#b91c1c">${esc(e.message)}</div>`;
            listBox.innerHTML = '';
            updateOkState();
          }
        };

        pasteInput.oninput = () => {
          clearTimeout(timer);
          timer = setTimeout(runPreview, 320);
        };

        okBtn.onclick = async () => {
          okBtn.disabled = true;
          okBtn.innerHTML = '<span class="spinner"></span> 入库中';
          try {
            let payload;
            if (tab === 'single') {
              payload = {
                entries: [{
                  email: ov.querySelector('#csEmail').value.trim(),
                  label: ov.querySelector('#csLabel').value.trim(),
                  login_type: ov.querySelector('#csType').value,
                  region_hint: ov.querySelector('#csRegion').value.trim(),
                  verify_url: ov.querySelector('#csVerifyUrl').value.trim(),
                  password: ov.querySelector('#csPassword').value,
                  totp_secret: ov.querySelector('#csTotp').value.trim(),
                  proxy_url: ov.querySelector('#csProxy').value.trim(),
                  remark: ov.querySelector('#csRemark').value.trim(),
                }],
                skip_existing: true,
              };
            } else {
              const overwrite = ov.querySelector('#cardOverwrite').checked;
              payload = {
                content: pasteInput.value.trim(),
                remark: ov.querySelector('#cardBatchRemark').value.trim(),
                skip_existing: !overwrite,
                overwrite_existing: overwrite,
              };
            }
            const r = await api('/admin/accounts/cards/import', {
              method: 'POST',
              body: JSON.stringify(payload),
            });
            closeFn();
            if ($('importResultCard')) Import.showResult(r, '免登录建档');
            const parts = [`新增 ${r.count} 个`];
            if (r.updated_count) parts.push(`更新 ${r.updated_count} 个`);
            if (r.skipped_count) parts.push(`跳过 ${r.skipped_count} 个`);
            toast(`✓ 建档完成：${parts.join('，')}`, 'ok');
            goPage('accounts');
            history.replaceState({}, '', '#accounts');
          } catch (e) {
            toast('建档失败：' + e.message, 'bad');
            okBtn.disabled = false;
            okBtn.textContent = '确认入库（暂不登录）';
          }
        };

        ov.querySelector('[data-cancel]').onclick = closeFn;
        setTimeout(() => pasteInput.focus(), 120);
      },
    });
  },

  /* ===== 粘贴导入 ===== */
  openPaste() {
    openModal({
      title: '粘贴导入',
      wide: true,
      body: `
        <div class="hint mb-3">
          支持任意常见格式，粘贴后自动识别：<br>
          <b>Cookie 头</b> · <b>JSON 对象</b> · <b>EditThisCookie 数组</b> · <b>Netscape cookies.txt</b> · <b>curl 命令</b> · <b>Set-Cookie</b>
        </div>
        <label>账号标签（可选）</label>
        <input type="text" id="pasteLabel" placeholder="例如：工作号" class="mb-3">
        <label>Cookie 内容</label>
        <textarea id="pasteInput" class="paste-area" placeholder="hatch_sess=...; hatch_vml=..."></textarea>
        <div id="pasteFormat"></div>
        <div id="pastePreview"></div>`,
      footer: `
        <button class="btn-ghost" data-cancel>取消</button>
        <button class="btn-primary" data-ok disabled>导入</button>`,
      onMount(ov, closeFn) {
        const input = ov.querySelector('#pasteInput');
        const okBtn = ov.querySelector('[data-ok]');
        let timer = null;

        input.oninput = () => {
          clearTimeout(timer);
          timer = setTimeout(() => Import.preview(ov, okBtn), 420);
        };

        okBtn.onclick = async () => {
          const content = input.value.trim();
          if (!content) return toast('请粘贴内容', 'warn');
          okBtn.disabled = true;
          okBtn.innerHTML = '<span class="spinner"></span> 导入中';
          try {
            const r = await api('/admin/import', {
              method: 'POST',
              body: JSON.stringify({
                content,
                label: ov.querySelector('#pasteLabel').value.trim(),
                mode: 'auto',
              }),
            });
            closeFn();
            Import.showResult(r, '粘贴导入');
            toast(`✓ 导入 ${r.count} 个账号`, 'ok');
            reloadActiveViews();
          } catch (e) {
            toast('导入失败：' + e.message, 'bad');
            okBtn.disabled = false;
            okBtn.textContent = '导入';
          }
        };
        ov.querySelector('[data-cancel]').onclick = closeFn;
        setTimeout(() => input.focus(), 120);
      },
    });
  },

  async preview(ov, okBtn) {
    const content = ov.querySelector('#pasteInput').value.trim();
    const fmtBox = ov.querySelector('#pasteFormat');
    const prevBox = ov.querySelector('#pastePreview');

    if (!content) {
      fmtBox.innerHTML = ''; prevBox.innerHTML = ''; okBtn.disabled = true;
      return;
    }

    try {
      const d = await api('/admin/import/preview', {
        method: 'POST',
        body: JSON.stringify({ content, mode: 'auto' }),
      });

      fmtBox.innerHTML = `
        <div class="format-hint">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><polyline points="20 6 9 17 4 12"/></svg>
          识别格式：${esc(d.format_hint)} · 解析出 ${d.count} 个账号
        </div>`;

      if (d.entries.length) {
        prevBox.innerHTML = '<div class="preview-list">' + d.entries.map(e => `
          <div class="preview-item">
            <div class="preview-head">
              <span class="preview-label">${esc(e.label) || '（未命名）'}</span>
              <span class="badge ${e.missing.length ? 'warn' : 'ok'}">
                ${e.missing.length ? '缺少 hatch_sess' : '核心凭证就绪'}
              </span>
            </div>
            <div class="cookie-chips">
              ${e.cookie_names.map(n => {
                const core = ['hatch_sess', 'hatch_vml', 'hatch_native_auth_device', 'hatch_gw'].includes(n);
                return `<span class="cookie-chip ${core ? 'core' : ''}">${esc(n)}</span>`;
              }).join('')}
            </div>
          </div>`).join('') + '</div>';
        okBtn.disabled = false;
      } else {
        prevBox.innerHTML = '<div class="format-hint" style="background:rgba(239,68,68,.12);color:#b91c1c">未识别出有效 cookie，请检查内容</div>';
        okBtn.disabled = true;
      }
    } catch (e) {
      fmtBox.innerHTML = `<div class="format-hint" style="background:rgba(239,68,68,.12);color:#b91c1c">${esc(e.message)}</div>`;
      prevBox.innerHTML = '';
      okBtn.disabled = true;
    }
  },

  /* ===== 文件导入 ===== */
  openFile() {
    openModal({
      title: '文件导入',
      wide: true,
      body: `
        <div class="drop-zone" id="dropZone">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="17 8 12 3 7 8"/><line x1="12" y1="3" x2="12" y2="15"/></svg>
          <h3>拖拽文件到这里</h3>
          <p>或点击选择 · 支持 .json / .txt / .har · 可多选</p>
        </div>
        <input type="file" id="fileInput" multiple accept=".json,.txt,.har,.cookies" hidden>
        <div id="fileList" class="mt-3"></div>`,
      footer: `
        <button class="btn-ghost" data-cancel>取消</button>
        <button class="btn-primary" data-ok disabled>导入</button>`,
      onMount(ov, closeFn) {
        const zone = ov.querySelector('#dropZone');
        const input = ov.querySelector('#fileInput');
        const okBtn = ov.querySelector('[data-ok]');
        let files = [];

        const renderFiles = () => {
          const list = ov.querySelector('#fileList');
          if (!files.length) { list.innerHTML = ''; okBtn.disabled = true; return; }
          list.innerHTML = files.map((f, i) => `
            <div class="preview-item" style="display:flex;align-items:center;justify-content:space-between">
              <span class="mono" style="font-size:12px">${esc(f.name)}</span>
              <span class="text-muted" style="font-size:11px">${fmtBytes(f.size)}</span>
              <button class="btn-ghost btn-xs" data-rm="${i}">移除</button>
            </div>`).join('');
          okBtn.disabled = false;
          list.querySelectorAll('[data-rm]').forEach(b => {
            b.onclick = () => { files.splice(+b.dataset.rm, 1); renderFiles(); };
          });
        };

        zone.onclick = () => input.click();
        input.onchange = () => { files = Array.from(input.files); renderFiles(); };
        zone.ondragover = (e) => { e.preventDefault(); zone.classList.add('dragover'); };
        zone.ondragleave = () => zone.classList.remove('dragover');
        zone.ondrop = (e) => {
          e.preventDefault();
          zone.classList.remove('dragover');
          files = Array.from(e.dataTransfer.files);
          renderFiles();
        };

        okBtn.onclick = async () => {
          if (!files.length) return;
          okBtn.disabled = true;
          okBtn.innerHTML = '<span class="spinner"></span> 导入中';
          const fd = new FormData();
          files.forEach(f => fd.append('files', f));
          try {
            const r = await api('/admin/import/files', { method: 'POST', body: fd });
            closeFn();
            Import.showFileResult(r);
            toast(`✓ 导入 ${r.total_added} 个账号`, r.fail_files ? 'warn' : 'ok');
            reloadActiveViews();
          } catch (e) {
            toast('导入失败：' + e.message, 'bad');
            okBtn.disabled = false;
            okBtn.textContent = '导入';
          }
        };
        ov.querySelector('[data-cancel]').onclick = closeFn;
      },
    });
  },

  /* ===== 浏览器扩展 ===== */
  openExtension() {
    openModal({
      title: '浏览器扩展导入',
      wide: true,
      body: `
        <div class="hint mb-3">
          muse.ai 的核心 cookie 带 <b>httpOnly</b> 标记，控制台读不到；扩展可直接抓取并安全推送至当前服务。
        </div>
        <div style="background:var(--bg-tertiary);border-radius:12px;padding:16px;margin-bottom:14px">
          <div style="font-weight:700;margin-bottom:10px">三步操作</div>
          <ol style="padding-left:20px;line-height:2;font-size:13px;color:var(--text-secondary)">
            <li>下载扩展压缩包并解压</li>
            <li>打开 <code>chrome://extensions</code> → 开启「开发者模式」→「加载已解压的扩展程序」</li>
            <li>登录 muse.ai，在扩展弹窗填入当前地址与 API Key，点一键导入</li>
          </ol>
        </div>
        <a href="/admin/extension" download>
          <button class="btn-primary" style="width:100%">下载扩展 (.zip)</button>
        </a>`,
      footer: '<button class="btn-ghost" data-close>关闭</button>',
      onMount(ov, closeFn) {
        ov.querySelector('[data-close]').onclick = closeFn;
      },
    });
  },

  /* ===== 批量导入 ===== */
  openBatch() {
    openModal({
      title: '批量导入',
      wide: true,
      body: `
        <div class="hint mb-3">
          每行一个账号，格式 <code>标签 | cookie串</code>（标签可省略）
        </div>
        <textarea id="batchInput" class="paste-area" style="min-height:220px" placeholder="工作号 | hatch_sess=aaa; hatch_vml=bbb
备用号 | hatch_sess=ddd; hatch_vml=eee"></textarea>
        <div id="batchPreview" class="mt-3"></div>`,
      footer: `
        <button class="btn-ghost" data-cancel>取消</button>
        <button class="btn-primary" data-ok>导入</button>`,
      onMount(ov, closeFn) {
        const input = ov.querySelector('#batchInput');
        let timer = null;

        input.oninput = () => {
          clearTimeout(timer);
          timer = setTimeout(async () => {
            const content = input.value.trim();
            const box = ov.querySelector('#batchPreview');
            if (!content) { box.innerHTML = ''; return; }
            try {
              const d = await api('/admin/import/preview', {
                method: 'POST',
                body: JSON.stringify({ content, mode: 'batch' }),
              });
              box.innerHTML = `<div class="format-hint">识别到 ${d.count} 个账号</div>`;
            } catch (e) {
              box.innerHTML = `<div class="format-hint" style="background:rgba(239,68,68,.12);color:#b91c1c">${esc(e.message)}</div>`;
            }
          }, 420);
        };

        ov.querySelector('[data-ok]').onclick = async () => {
          const content = input.value.trim();
          if (!content) return toast('请输入内容', 'warn');
          try {
            const r = await api('/admin/import', {
              method: 'POST',
              body: JSON.stringify({ content, mode: 'batch' }),
            });
            closeFn();
            Import.showResult(r, '批量导入');
            toast(`✓ 导入 ${r.count} 个账号`, 'ok');
            reloadActiveViews();
          } catch (e) {
            toast('导入失败：' + e.message, 'bad');
          }
        };
        ov.querySelector('[data-cancel]').onclick = closeFn;
        setTimeout(() => input.focus(), 120);
      },
    });
  },

  /* ===== 备份恢复 ===== */
  openRestore() {
    const input = document.createElement('input');
    input.type = 'file';
    input.accept = '.json';
    input.onchange = async () => {
      const file = input.files[0];
      if (!file) return;
      const text = await file.text();
      try {
        const data = JSON.parse(text);
        const accounts = data.accounts || (Array.isArray(data) ? data : []);
        if (!accounts.length) return toast('备份文件里没有账号', 'warn');
        const confirmed = await confirmDialog(`将从备份导入最多 ${accounts.length} 个账号（自动跳过重复），确定继续？`, { title: '恢复备份' });
        if (!confirmed) return;
        const r = await api('/admin/import', {
          method: 'POST',
          body: JSON.stringify({ content: text, mode: 'auto' }),
        });
        this.showResult(r, '备份恢复');
        toast(`✓ 恢复 ${r.count} 个账号${r.skipped_count ? `，跳过 ${r.skipped_count} 个重复` : ''}`, 'ok');
        reloadActiveViews();
      } catch (e) {
        toast('备份文件解析失败：' + e.message, 'bad');
      }
    };
    input.click();
  },

  /* ===== 导出 ===== */
  async doExport() {
    try {
      const r = await fetch('/admin/export', {
        headers: { 'Authorization': 'Bearer ' + State.key },
      });
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const blob = await r.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `muse-accounts-${new Date().toISOString().slice(0, 10)}.json`;
      a.click();
      URL.revokeObjectURL(url);
      toast('✓ 已导出备份 JSON', 'ok');
    } catch (e) {
      toast('导出失败：' + e.message, 'bad');
    }
  },

  showResult(r, title) {
    const card = $('importResultCard');
    const box = $('importResult');
    card.hidden = false;

    let html = `<div class="format-hint" style="background:rgba(34,197,94,.12);color:#15803d">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5"><polyline points="20 6 9 17 4 12"/></svg>
      ${esc(title)}完成：成功 ${r.count} 个${r.skipped_count ? `，跳过 ${r.skipped_count} 个重复` : ''}
    </div>`;

    if (r.added?.length) {
      html += '<div class="preview-list">' + r.added.map(a => `
        <div class="preview-item">
          <div class="preview-head">
            <span class="preview-label">${esc(a.label) || a.id}</span>
            <span class="badge ${a.pending ? 'info' : (a.missing?.length ? 'warn' : 'ok')}">
              ${a.pending ? '待登录（已建档）' : (a.missing?.length ? '缺少 hatch_sess' : `${a.cookie_count} 个 cookie`)}
            </span>
          </div>
        </div>`).join('') + '</div>';
    }

    if (r.skipped?.length) {
      html += `<div class="hint mt-3">跳过重复：${r.skipped.map(s => esc(s.label || '(无标签)')).join('、')}</div>`;
    }

    box.innerHTML = html;
  },

  showFileResult(r) {
    const card = $('importResultCard');
    const box = $('importResult');
    card.hidden = false;

    let html = `<div class="format-hint" style="background:rgba(34,197,94,.12);color:#15803d">
      成功 ${r.ok_files} 个文件，失败 ${r.fail_files} 个，共导入 ${r.total_added} 个账号
    </div><div class="preview-list">`;

    r.results.forEach(res => {
      html += `<div class="preview-item">
        <div class="preview-head">
          <span class="preview-label mono" style="font-size:12px">${esc(res.file)}</span>
          <span class="badge ${res.ok ? 'ok' : 'bad'}">${res.ok ? '成功' : '失败'}</span>
        </div>
        ${res.ok
          ? `<div class="text-muted text-sm">${esc(res.format || '')} · 新增 ${res.added.length} 个账号</div>`
          : `<div class="text-muted text-sm">${esc(res.error || '')}</div>`}
      </div>`;
    });

    html += '</div>';
    box.innerHTML = html;
  },

  clearResult() {
    $('importResultCard').hidden = true;
    $('importResult').innerHTML = '';
  },
};
