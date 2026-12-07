/* settings.js */

const Settings = {
  async load() {
    try {
      const d = await api('/admin/apikey');
      $('inBase').value = d.base_url || (location.origin + '/v1');
      $('inKey').value = d.api_key || '';
      $('selTheme').value = document.documentElement.getAttribute('data-theme') || 'light';
      $('selColor').value = document.documentElement.getAttribute('data-theme-color') || '';

      const st = await api('/admin/status');
      const s = st.stats || {};
      const q = st.generation_queue || {};
      if ($('inQueueTimeout') && q.queue_timeout != null) {
        $('inQueueTimeout').value = q.queue_timeout;
      }
      const openCount = Object.keys(st.open_browsers || {}).length;
      $('settingsStatus').innerHTML = `
        账号 ${s.total || 0} 个（可用 ${s.healthy || 0} · 待登录 ${s.pending || 0} · 异常 ${s.error || 0} · 禁用 ${s.disabled || 0}）<br>
        独立 Chrome 窗口：${openCount} 个运行中 · API 生成浏览器：${st.browser_running ? '运行中' : '空闲'} · 原生 Noise 直连：${st.native_protocol_available ? '已就绪（优先免浏览器对话/纯 HTTP 查额度）' : '未启用（回退浏览器模式）'}<br>
        运行策略：${st.conservative_mode ? '低风控保守模式（默认不预热无头、后台不盲目唤醒 VM）' : '常规保活模式'}<br>
        媒体文件：${st.media_count || 0} 个`;

      await this.loadNetworkAndSync();
      await this.loadFrontProxy();
      await this.loadSubkeys();
      await this.loadSnapshots();
      await this.loadAlertsConfig();
      if (typeof PromptStudio !== 'undefined' && PromptStudio.renderSettingsProviders) {
        await PromptStudio.renderSettingsProviders('llmProvidersRoot');
      }
    } catch (e) {
      if (State.authOK === false) renderAuthGate();
      else toast('读取设置失败：' + e.message, 'bad');
    }
  },

  /* ===== 定时错峰巡检与手机告警推送 ===== */
  async loadAlertsConfig() {
    try {
      const c = await api('/admin/alerts/config');
      if ($('alEnabled')) $('alEnabled').checked = Boolean(c.enabled);
      if ($('alPatrolEnabled')) $('alPatrolEnabled').checked = Boolean(c.daily_patrol_enabled);
      if ($('alBarkUrl')) $('alBarkUrl').value = c.bark_url || '';
      if ($('alWebhookUrl')) $('alWebhookUrl').value = c.webhook_url || '';
      if ($('alTgToken')) $('alTgToken').value = c.telegram_bot_token || '';
      if ($('alTgChatId')) $('alTgChatId').value = c.telegram_chat_id || '';
      if ($('alMinHealthy')) $('alMinHealthy').value = c.min_healthy_accounts ?? 2;
      if ($('alPatrolHour')) $('alPatrolHour').value = c.daily_patrol_hour ?? 4;
      if ($('alPatrolInterval')) $('alPatrolInterval').value = c.patrol_interval_sec ?? 25;
      const stEl = $('patrolStatusText');
      if (stEl) {
        const ps = c.patrol_state || {};
        if (ps.running) {
          stEl.textContent = `⏳ 巡检进行中 (${ps.done || 0}/${ps.total || 0})：${ps.message || ''}`;
        } else if (c.last_patrol_summary) {
          stEl.textContent = `最近巡检（${c.last_patrol_date || '今天'}）：${c.last_patrol_summary}`;
        } else {
          stEl.textContent = '尚未执行过定时巡检（可点击右上角「立即错峰巡检」手动体验）';
        }
      }
    } catch (e) { /* ignore on older nodes */ }
  },

  async saveAlertsConfig() {
    const payload = {
      enabled: Boolean($('alEnabled')?.checked),
      daily_patrol_enabled: Boolean($('alPatrolEnabled')?.checked),
      bark_url: ($('alBarkUrl')?.value || '').trim(),
      webhook_url: ($('alWebhookUrl')?.value || '').trim(),
      telegram_bot_token: ($('alTgToken')?.value || '').trim(),
      telegram_chat_id: ($('alTgChatId')?.value || '').trim(),
      min_healthy_accounts: Number($('alMinHealthy')?.value ?? 2),
      daily_patrol_hour: Number($('alPatrolHour')?.value ?? 4),
      patrol_interval_sec: Number($('alPatrolInterval')?.value ?? 25),
    };
    try {
      await api('/admin/alerts/config', { method: 'PATCH', body: JSON.stringify(payload) });
      toast('✓ 告警推送与巡检设置已保存', 'ok');
      this.loadAlertsConfig();
    } catch (e) {
      toast('保存失败：' + e.message, 'bad');
    }
  },

  async testAlertPush() {
    await this.saveAlertsConfig();
    try {
      const r = await api('/admin/alerts/test', { method: 'POST' });
      const ch = Object.entries(r.channels || {}).map(([k, v]) => `${k}: ${v}`).join('，');
      toast('✓ 测试推送成功（' + (ch || '已发送') + '）', 'ok');
    } catch (e) {
      toast('测试推送失败：' + e.message, 'bad');
    }
  },

  async runPatrolNow() {
    try {
      const r = await api('/admin/patrol/run', { method: 'POST' });
      toast('✓ ' + (r.message || '已启动错峰巡检'), 'ok');
      this.loadAlertsConfig();
    } catch (e) {
      toast('启动巡检失败：' + e.message, 'bad');
    }
  },

  /* ===== 专用 API 子 Key 管理 ===== */
  async loadSubkeys() {
    const box = $('subkeysBox');
    if (!box) return;
    try {
      const d = await api('/admin/subkeys');
      const list = d.subkeys || [];
      if (!list.length) {
        box.innerHTML = '<div class="text-muted" style="font-size:12px">尚未签发专用子 Key。点击右上角「+ 签发专用子 Key」即可为 Codex / Cherry Studio 分配仅限调用 /v1/* 的隔离密钥。</div>';
        return;
      }
      box.innerHTML = list.map(k => `
        <div class="preview-item">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
            <div>
              <div style="font-weight:700;font-size:13px">${esc(k.name)} <span class="mono text-muted" style="font-size:11.5px;margin-left:6px">${esc(k.prefix)}</span></div>
              <div class="text-muted" style="font-size:11px;margin-top:2px">
                创建：${fmtTime(k.created_at)} · 已调用 ${k.use_count || 0} 次 · 最近使用：${k.last_used ? ago(k.last_used) : '从未'}
              </div>
            </div>
            <button type="button" class="btn-danger btn-xs" onclick="Settings.deleteSubkey(${escJsAttr(k.id)}, ${escJsAttr(k.name)})">吊销</button>
          </div>
        </div>`).join('');
    } catch (e) {
      box.innerHTML = '<div class="text-muted" style="font-size:12px">当前节点暂不支持子 Key 管理</div>';
    }
  },

  createSubkey() {
    openModal({
      title: '签发专用 API 子 Key（仅限 /v1/*）',
      body: `
        <div class="hint mb-3">子 Key 仅可用于 OpenAI 兼容接口（对话 / 生图 / 生视频），<b>无法访问管理后台或读取任何账号密码</b>。</div>
        <div class="form-group">
          <label>用途名称</label>
          <input type="text" id="skNameInput" placeholder="例如：Codex CLI / Cherry Studio / 手机客户端">
        </div>`,
      footer: '<button class="btn-ghost" data-cancel>取消</button><button class="btn-primary" data-ok>签发子 Key</button>',
      onMount(ov, closeFn) {
        const inp = ov.querySelector('#skNameInput');
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-ok]').onclick = async () => {
          try {
            const r = await api('/admin/subkeys', {
              method: 'POST',
              body: JSON.stringify({ name: inp.value.trim() }),
            });
            closeFn();
            Settings.loadSubkeys();
            openModal({
              title: '✓ 专用 API 子 Key 已签发（仅显示这一次）',
              body: `
                <div class="hint mb-3">请立即复制保存，关闭窗口后将只显示脱敏前缀：</div>
                <div class="copyline">
                  <input type="text" id="skCreatedVal" class="mono" value="${esc(r.api_key)}" readonly>
                  <button type="button" class="btn-primary btn-sm" id="skCopyNow">一键复制</button>
                </div>`,
              footer: '<button class="btn-primary" data-close>我已保存</button>',
              onMount(ov2, close2) {
                ov2.querySelector('#skCopyNow').onclick = () => Accounts.copyText(r.api_key, '专用 API 子 Key 已复制');
                ov2.querySelector('[data-close]').onclick = close2;
              },
            });
          } catch (e) {
            toast('签发失败：' + e.message, 'bad');
          }
        };
        setTimeout(() => inp.focus(), 80);
      },
    });
  },

  async deleteSubkey(id, name) {
    if (!await confirmDialog(`确定吊销子 Key「${name}」？使用该 Key 的客户端将立即失效。`, { danger: true, title: '吊销专用子 Key' })) return;
    try {
      await api(`/admin/subkeys/${id}`, { method: 'DELETE' });
      toast('✓ 子 Key 已吊销', 'ok');
      this.loadSubkeys();
    } catch (e) {
      toast('吊销失败：' + e.message, 'bad');
    }
  },

  /* ===== 口令加密备份 (.musevault) 与每日滚动快照 ===== */
  async loadSnapshots() {
    const box = $('snapshotsBox');
    if (!box) return;
    try {
      const d = await api('/admin/snapshots');
      const list = d.snapshots || [];
      if (!list.length) {
        box.innerHTML = '<div class="text-muted" style="font-size:12px">暂无本地滚动快照（账号变动时每天自动生成 1 份，最多保留 7 天；也可点「立即拍快照」）</div>';
        return;
      }
      box.innerHTML = list.map(s => `
        <div class="preview-item">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
            <div>
              <div class="mono" style="font-weight:700;font-size:12.5px">${esc(s.name)}</div>
              <div class="text-muted" style="font-size:11px;margin-top:2px">${s.count} 个账号 · ${esc(fmtBytes(s.bytes))} · ${fmtTime(s.mtime)}</div>
            </div>
            <button type="button" class="btn-ghost btn-xs" onclick="Settings.restoreSnapshot(${escJsAttr(s.name)})">回滚合并此快照</button>
          </div>
        </div>`).join('');
    } catch (e) {
      box.innerHTML = '<div class="text-muted" style="font-size:12px">当前节点暂不支持本地快照管理</div>';
    }
  },

  async createSnapshot() {
    try {
      const r = await api('/admin/snapshots', { method: 'POST' });
      toast('✓ ' + (r.message || '快照已保存'), 'ok');
      this.loadSnapshots();
    } catch (e) {
      toast('创建失败：' + e.message, 'bad');
    }
  },

  async restoreSnapshot(name) {
    if (!await confirmDialog(`确定从本地快照「${name}」还原合并账号库？（采用智能增量合并，不会破坏更新的数据）`, { title: '回滚本地快照' })) return;
    try {
      const r = await api(`/admin/snapshots/${encodeURIComponent(name)}/restore`, { method: 'POST' });
      toast('✓ ' + (r.message || '快照已还原'), 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('还原失败：' + e.message, 'bad');
    }
  },

  openEncryptedExport() {
    openModal({
      title: '🔐 导出加密备份 (.musevault)',
      body: `
        <div class="hint mb-3">将全部账号凭据、2FA 密钥、指纹与代理进行 <b>PBKDF2-SHA256 + HMAC 认证加密</b>。请妥善记住口令，口令丢失无法找回。</div>
        <div class="form-group">
          <label>设置加密口令（至少 6 位）</label>
          <input type="password" id="encExpPass1" placeholder="输入强口令" autocomplete="new-password">
        </div>
        <div class="form-group mt-2">
          <label>确认加密口令</label>
          <input type="password" id="encExpPass2" placeholder="再次输入口令" autocomplete="new-password">
        </div>`,
      footer: '<button class="btn-ghost" data-cancel>取消</button><button class="btn-primary" data-ok>加密并下载</button>',
      onMount(ov, closeFn) {
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-ok]').onclick = async () => {
          const p1 = ov.querySelector('#encExpPass1').value;
          const p2 = ov.querySelector('#encExpPass2').value;
          if (p1.length < 6) return toast('口令至少需要 6 位', 'warn');
          if (p1 !== p2) return toast('两次输入的口令不一致', 'warn');
          try {
            const r = await api('/admin/backup/encrypted', {
              method: 'POST',
              body: JSON.stringify({ passphrase: p1 }),
            });
            const blob = new Blob([JSON.stringify(r.vault, null, 2)], { type: 'application/json;charset=utf-8' });
            downloadBlob(blob, r.filename || 'muse-hub-vault.musevault');
            toast(`✓ 已加密导出 ${r.account_count} 个账号`, 'ok');
            closeFn();
          } catch (e) {
            toast('加密导出失败：' + e.message, 'bad');
          }
        };
      },
    });
  },

  openEncryptedRestore() {
    openModal({
      title: '🔓 解密还原 .musevault 备份',
      body: `
        <div class="form-group">
          <label>选择 .musevault 加密备份文件</label>
          <input type="file" id="encResFile" accept=".musevault,.json">
        </div>
        <div class="form-group mt-2">
          <label>输入解密口令</label>
          <input type="password" id="encResPass" placeholder="导出时设置的口令">
        </div>`,
      footer: '<button class="btn-ghost" data-cancel>取消</button><button class="btn-primary" data-ok>解密并还原</button>',
      onMount(ov, closeFn) {
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-ok]').onclick = async () => {
          const file = ov.querySelector('#encResFile').files?.[0];
          const pass = ov.querySelector('#encResPass').value;
          if (!file) return toast('请先选择 .musevault 文件', 'warn');
          if (!pass) return toast('请输入解密口令', 'warn');
          try {
            const text = await file.text();
            const r = await api('/admin/backup/encrypted/restore', {
              method: 'POST',
              body: JSON.stringify({ passphrase: pass, vault: text }),
            });
            toast('✓ ' + (r.message || '加密备份还原成功'), 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('解密失败：' + e.message, 'bad');
          }
        };
      },
    });
  },

  async loadNetworkAndSync() {
    try {
      const [net, syncCfg] = await Promise.all([
        api('/admin/network-info'),
        api('/admin/sync/config'),
      ]);
      this._lanEnabled = Boolean(net.lan_enabled);
      const lanBtn = $('btnToggleLan');
      if (lanBtn) {
        lanBtn.textContent = net.lan_enabled ? '当前：多端可访问 (切回仅本机)' : '当前：仅本机 (开启多端访问)';
      }
      if ($('inPublicBase')) $('inPublicBase').value = net.public_base || '';

      const box = $('netUrlsBox');
      if (box) {
        const keyParam = State.key ? `?key=${encodeURIComponent(State.key)}` : '';
        const items = (net.urls || []).map(u => {
          const quickUrl = `${u.url}${keyParam}`;
          return `<div class="preview-item">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div style="min-width:0;flex:1">
                <div class="text-muted" style="font-size:11px">${esc(u.label)}</div>
                <div class="mono" style="font-size:12px;word-break:break-all">${esc(u.url)}</div>
              </div>
              <div style="display:flex;gap:6px;flex-wrap:wrap">
                <button type="button" class="btn-ghost btn-xs" onclick="Accounts.copyText(${escJsAttr(u.url)},'网页地址已复制')">复制网址</button>
                ${State.key ? `<button type="button" class="btn-primary btn-xs" onclick="Accounts.copyText(${escJsAttr(quickUrl)},'免输密钥直达链接已复制')">复制直达链接</button>` : ''}
              </div>
            </div>
          </div>`;
        });
        if (!net.lan_enabled) {
          items.push(`<div class="hint">当前仅监听 <code>127.0.0.1:${net.port}</code>。点击右上角「开启多端访问」并重启服务后，同 Wi‑Fi 手机/平板可通过 <code>${esc((net.lan_ips && net.lan_ips[0]) || '本机IP')}:${net.port}</code> 打开。</div>`);
        }
        if (net.tailscale && net.tailscale.installed && !net.tailscale.running) {
          items.push(`<div class="hint">检测到本机已安装 Tailscale（当前未连接），开启并登录 Tailscale 后即可自动生成跨地区加密内网访问地址。</div>`);
        }
        box.innerHTML = items.join('');
      }

      if ($('inSyncUrl')) $('inSyncUrl').value = syncCfg.remote_url || '';
      if ($('inSyncKey')) {
        $('inSyncKey').value = '';
        $('inSyncKey').placeholder = syncCfg.has_key ? '••••••（已保存，留空不改）' : 'm2a_...';
      }
      if ($('chkAutoSync')) $('chkAutoSync').checked = Boolean(syncCfg.auto_sync);
      if ($('chkSyncIncludeProxy')) $('chkSyncIncludeProxy').checked = Boolean(syncCfg.include_proxy);
      if ($('syncStatusText')) {
        $('syncStatusText').textContent = syncCfg.last_sync_at
          ? `上次同步：${fmtTime(syncCfg.last_sync_at)} · ${syncCfg.last_result || '成功'}`
          : (syncCfg.remote_url ? `已配置远程节点 ${syncCfg.remote_url}，可点右上角「立即双向同步」` : '尚未配置远程双向同步');
      }
    } catch (e) {}
  },

  async restartServer(silentConfirm = false) {
    if (!silentConfirm && !await confirmDialog('将自动重启本地 Muse Hub 后台服务（约 2 秒后自动恢复），确定继续？', { title: '重启服务' })) {
      return;
    }
    try {
      const r = await api('/admin/server/restart', { method: 'POST' });
      toast(r.message || '正在重启服务…', 'warn');
      setTimeout(async () => {
        for (let i = 0; i < 12; i++) {
          try {
            const h = await fetch('/healthz', { cache: 'no-store' });
            if (h.ok) {
              toast('✓ 服务重启完成，已自动重连', 'ok');
              await Settings.load();
              return;
            }
          } catch (e) {}
          await new Promise(res => setTimeout(res, 600));
        }
        toast('服务仍在重启中，请稍后手动刷新页面', 'warn');
      }, 1200);
    } catch (e) {
      toast('自动重启不可用：' + e.message, 'bad');
    }
  },

  async toggleLan() {
    const next = !this._lanEnabled;
    try {
      await api('/admin/network-mode', {
        method: 'POST',
        body: JSON.stringify({ lan_enabled: next }),
      });
      toast(next ? '已切换为多端可访问，正在自动重启生效…' : '已切回仅本机访问，正在自动重启生效…', 'ok');
      await this.restartServer(true);
    } catch (e) {
      toast('切换失败：' + e.message, 'bad');
    }
  },

  async savePublicBase() {
    const val = $('inPublicBase').value.trim();
    try {
      await api('/admin/network-mode', {
        method: 'POST',
        body: JSON.stringify({ public_base: val }),
      });
      toast('✓ 对外基准地址已保存', 'ok');
      await this.loadNetworkAndSync();
    } catch (e) {
      toast('保存失败：' + e.message, 'bad');
    }
  },

  async loadFrontProxy() {
    try {
      const fp = await api('/admin/proxy/front');
      if ($('fpEnabled')) $('fpEnabled').checked = Boolean(fp.enabled);
      if ($('fpServer')) $('fpServer').value = fp.server || '';
      if ($('fpUser')) $('fpUser').value = fp.username || '';
      if ($('fpPass')) {
        $('fpPass').value = '';
        $('fpPass').placeholder = fp.has_password ? '••••••（已保存，留空不改）' : '';
      }
      if ($('fpStatusText')) {
        $('fpStatusText').textContent = fp.server
          ? `当前前置中转：${fp.server}（${fp.enabled ? '已启用，供勾选二级中转的账号使用' : '已保存但未启用'}）`
          : '尚未配置全局前置中转代理';
      }
    } catch (e) { /* 云端纯静态节点忽略 */ }
  },

  async saveFrontProxy() {
    const server = ($('fpServer')?.value || '').trim();
    const username = ($('fpUser')?.value || '').trim();
    const password = $('fpPass')?.value ?? '';
    const enabled = Boolean($('fpEnabled')?.checked);
    const payload = { enabled, server, username };
    if (password !== '') payload.password = password;
    try {
      const r = await api('/admin/proxy/front', {
        method: 'PUT',
        body: JSON.stringify(payload),
      });
      toast('✓ ' + (r.message || '全局前置代理已保存'), 'ok');
      await this.loadFrontProxy();
    } catch (e) {
      toast('保存失败：' + e.message, 'bad');
    }
  },

  async clearFrontProxy() {
    try {
      await api('/admin/proxy/front', {
        method: 'PUT',
        body: JSON.stringify({ enabled: false, server: '' }),
      });
      toast('✓ 已清空全局前置中转代理', 'ok');
      await this.loadFrontProxy();
    } catch (e) {
      toast('清空失败：' + e.message, 'bad');
    }
  },

  async testFrontProxy() {
    const server = ($('fpServer')?.value || '').trim();
    const username = ($('fpUser')?.value || '').trim();
    const password = $('fpPass')?.value ?? '';
    const stEl = $('fpStatusText');
    if (stEl) stEl.textContent = '正在测试全局前置代理连通性…';
    try {
      const payload = { server, username };
      if (password !== '') payload.password = password;
      const r = await api('/admin/proxy/front/test', {
        method: 'POST',
        body: JSON.stringify(payload),
      });
      if (stEl) stEl.textContent = r.message || (r.ok ? '前置连通正常' : '前置连接失败');
      toast(r.ok ? ('✓ ' + (r.message || '前置连通正常')) : (r.message || '前置连接失败'), r.ok ? 'ok' : 'warn');
    } catch (e) {
      if (stEl) stEl.textContent = '测试出错：' + e.message;
      toast('测试失败：' + e.message, 'bad');
    }
  },

  async saveSyncConfig() {
    const remote_url = $('inSyncUrl').value.trim();
    const remote_key = $('inSyncKey').value.trim();
    const auto_sync = $('chkAutoSync') ? $('chkAutoSync').checked : false;
    const include_proxy = $('chkSyncIncludeProxy') ? $('chkSyncIncludeProxy').checked : false;
    try {
      await api('/admin/sync/config', {
        method: 'PUT',
        body: JSON.stringify({ remote_url, remote_key, auto_sync, include_proxy }),
      });
      toast('✓ 远程同步配置已保存', 'ok');
      await this.loadNetworkAndSync();
    } catch (e) {
      toast('保存失败：' + e.message, 'bad');
    }
  },

  async syncRemote() {
    const remote_url = $('inSyncUrl') ? $('inSyncUrl').value.trim() : '';
    const remote_key = $('inSyncKey') ? $('inSyncKey').value.trim() : '';
    const include_proxy = $('chkSyncIncludeProxy') ? $('chkSyncIncludeProxy').checked : false;
    toast('正在与远程节点双向合并账号数据…');
    try {
      const r = await api('/admin/sync/remote', {
        method: 'POST',
        body: JSON.stringify({ remote_url, remote_key, include_proxy }),
      });
      toast('✓ ' + (r.message || '同步完成'), 'ok');
      await this.loadNetworkAndSync();
      reloadActiveViews();
    } catch (e) {
      toast('同步失败：' + e.message, 'bad');
    }
  },
  copy(id) {
    const el = $(id);
    if (!el || !el.value) return toast('无可复制内容', 'warn');
    if (typeof Accounts !== 'undefined' && Accounts.copyText) {
      Accounts.copyText(el.value, '已复制', id === 'inKey');
    } else if (navigator.clipboard) {
      navigator.clipboard.writeText(el.value).then(() => toast('已复制', 'ok')).catch(() => toast('复制失败，请手动选中复制', 'warn'));
    }
  },
  toggleKey() {
    const el = $('inKey');
    el.type = el.type === 'password' ? 'text' : 'password';
  },
  async rotateKey() {
    if (!await confirmDialog('轮换后会生成新 Key 并立即使旧 Key 失效，确定继续？', { danger: true, title: '轮换 API Key' })) return;
    try {
      const r = await api('/admin/apikey/rotate', { method: 'POST' });
      State.key = r.api_key;
      localStorage.setItem(KEY_STORE, r.api_key);
      $('inKey').value = r.api_key;
      toast('✓ ' + (r.message || '已更新 API Key'), 'ok');
    } catch (e) {
      toast('轮换失败：' + e.message, 'bad');
    }
  },
  async saveQueue() {
    const val = Number($('inQueueTimeout').value);
    if (Number.isNaN(val) || val < 0 || val > 86400) return toast('请输入 0~86400 的整数', 'warn');
    try {
      await api('/admin/generation-queue', {
        method: 'PUT',
        body: JSON.stringify({ queue_timeout: Math.floor(val) }),
      });
      toast('✓ 已保存排队超时配置', 'ok');
    } catch (e) {
      toast('保存失败：' + e.message, 'bad');
    }
  },
  setTheme(mode) { applyTheme(mode, document.documentElement.getAttribute('data-theme-color')); },
  setColor(color) { applyTheme(document.documentElement.getAttribute('data-theme'), color); },
};
