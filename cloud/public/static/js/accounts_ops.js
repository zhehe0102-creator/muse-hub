/* ============================================
   Muse Hub · 账号池浏览器、代理测速、防封审计与凭证/备份管理 (accounts_ops.js)
   ============================================ */

Object.assign(Accounts, {
  async openBestBrowser() {
    toast('正在智能挑选余量最高且无同 IP 冲突的最佳账号…');
    try {
      const r = await api('/admin/browsers/open-best', { method: 'POST' });
      toast('✓ ' + (r.message || '已打开最佳可用号'), 'ok');
      reloadActiveViews();
    } catch (e) {
      toast(e.message || '暂无可打开的最佳账号', 'warn');
    }
  },

  async openBrowser(id, skipPreflight = false) {
    if (!skipPreflight) {
      try {
        const pf = await api(`/admin/accounts/${id}/browser/preflight`);
        if (pf && !pf.already_open && !pf.safe && pf.warnings && pf.warnings.length) {
          const conflicts = pf.conflicts || [];
          openModal({
            title: '🛡 防关联启动安全提醒',
            wide: true,
            body: `
              <div class="hint mb-3">检测到以下可能触发同 IP 关联或风控的风险，建议先处理再打开独立浏览器：</div>
              ${pf.warnings.map(w => `
                <div class="audit-finding ${esc(w.level || 'medium')}">
                  <div style="font-weight:700;font-size:13px">${w.level === 'high' ? '⚠️ 高风险提醒' : '💡 风控提示'}</div>
                  <div class="text-muted" style="font-size:12.5px;margin-top:4px">${esc(w.message)}</div>
                </div>`).join('')}`,
            footer: `
              ${conflicts.length ? `<button class="btn-primary" data-close-conflicts>先关闭冲突窗口并打开</button>` : ''}
              <button class="btn-ghost" data-proxy>去配置独立代理</button>
              <button class="btn-ghost" data-force>仍继续打开</button>
              <button class="btn-ghost" data-cancel>取消</button>`,
            onMount(ov, closeFn) {
              ov.querySelector('[data-cancel]').onclick = closeFn;
              ov.querySelector('[data-proxy]').onclick = () => { closeFn(); Accounts.openProxy(id); };
              ov.querySelector('[data-force]').onclick = () => { closeFn(); Accounts.openBrowser(id, true); };
              const cc = ov.querySelector('[data-close-conflicts]');
              if (cc) {
                cc.onclick = async () => {
                  cc.disabled = true;
                  for (const c of conflicts) {
                    try { await api(`/admin/accounts/${c.account_id}/browser/close`, { method: 'POST' }); } catch (e) {}
                  }
                  closeFn();
                  Accounts.openBrowser(id, true);
                };
              }
            },
          });
          return;
        }
      } catch (e) {}
    }
    toast('正在启动独立防关联 Chrome 窗口…');
    try {
      const r = await api(`/admin/accounts/${id}/browser/open`, { method: 'POST' });
      toast('✓ ' + (r.message || '已打开'), 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('打开失败：' + e.message, 'bad');
    }
  },

  async toggleAllowApi(id) {
    const acc = State.accounts.find(a => a.id === id);
    if (!acc) return;
    const prev = acc.allow_api !== false;
    const next = !prev;
    // 乐观更新单卡 DOM，失败回滚
    acc.allow_api = next;
    this.patchAccountNode(id);
    this.updateFilterCounts();
    try {
      await api(`/admin/accounts/${id}`, {
        method: 'PATCH',
        body: JSON.stringify({ allow_api: next }),
      });
      toast(next ? '⚡ 已允许该账号参与 API 调度' : '🛡 已设为「仅手工自用」，API 绝不调度此号', 'ok');
    } catch (e) {
      acc.allow_api = prev;
      this.patchAccountNode(id);
      this.updateFilterCounts();
      toast('切换失败：' + e.message, 'bad');
    }
  },

  async clearCooldown(id) {
    const acc = State.accounts.find(a => a.id === id);
    const prevActive = acc ? acc.cooldown_active : false;
    const prevUntil = acc ? acc.cooldown_until : 0;
    const prevReason = acc ? acc.cooldown_reason : '';
    if (acc) {
      acc.cooldown_active = false;
      acc.cooldown_until = 0;
      acc.cooldown_reason = '';
      this.patchAccountNode(id);
    }
    try {
      await api(`/admin/accounts/${id}/cooldown/clear`, { method: 'POST' });
      toast('✓ 已解除该账号的风控冷却状态', 'ok');
    } catch (e) {
      if (acc) {
        acc.cooldown_active = prevActive;
        acc.cooldown_until = prevUntil;
        acc.cooldown_reason = prevReason;
        this.patchAccountNode(id);
      }
      toast('解除失败：' + e.message, 'bad');
    }
  },

  async batchAllowApi(flag) {
    const ids = Array.from(this.selectedIds);
    if (!ids.length) return toast('请先勾选账号', 'warn');
    try {
      const r = await api('/admin/accounts/batch', {
        method: 'POST',
        body: JSON.stringify({ ids, action: 'set_allow_api', allow_api: Boolean(flag) }),
      });
      toast(`✓ 已将 ${r.affected} 个账号设为${flag ? '允许参与 API' : '仅手工自用（隔离 API）'}`, 'ok');
      this.load();
    } catch (e) {
      toast('操作失败：' + e.message, 'bad');
    }
  },

  openAntiBanGuide() {
    return this.openAntiBanAudit('guide');
  },

  async openAntiBanAudit(initialTab = 'audit') {
    let audit;
    try {
      audit = await api('/admin/antiban/audit');
    } catch (e) {
      return toast('体检失败：' + e.message, 'bad');
    }
    const sc = audit.score ?? 100;
    const scCls = sc >= 85 ? 'good' : sc >= 65 ? 'warn' : 'bad';
    const findings = audit.findings || [];

    const banCauses = [
      {
        sev: 'high',
        tag: '高危 · 频发第一',
        title: '1. IP 污染、跨区跳动与同 IP 集群登录',
        detail: 'Meta 对机房/VPS/公共机场 IP 信任度极低，极易触发 Waitlist 或封控；短时间跨国家切换 IP（Location Flips）或开启 iCloud 专用代理会被判「异地盗号（ATO）」；同一出口 IP 同时活跃超过 3～5 个号，或单日连续登录大量账号，极易触发成批自拍验证与连坐封禁。',
        action: '建议：优先独享/住宅静态 IP；必须多号共用节点时，单日登录 ≤ 3～5 个号、同时在线 ≤ 3～5 个号，且账号长期绑定固定地区节点不乱跳。',
      },
      {
        sev: 'high',
        tag: '高危 · 关联根源',
        title: '2. 浏览器指纹、时区语言冲突与同浏览器串号',
        detail: 'IP 在美国但系统时区是北京时间/语言为 zh-CN，或 WebRTC/DNS 泄露本机真实 IP，会直接拉满风险分；多个号共用同一个 Chrome 配置文件、Cookie、Canvas/WebGL 指纹，会被 Meta 关联图谱（Association Crawler）串成同一控制人，一号异常波及全池。',
        action: '建议：始终通过 Muse Hub 独立防关联窗口访问，确保每个号独立目录 + 独立指纹 + 地区自动对齐时区与语言，禁止在普通浏览器切号。',
      },
      {
        sev: 'high',
        tag: '高危 · Muse 专属雷区',
        title: '3. 开启「自动批准 Skill」与高频 Agent 越权操作',
        detail: '实测社区最高频的 Muse 封号诱因：开启自动批准 Skill 让 Agent 无人值守高频执行网页自动化，易瞬间触发 Meta 安全警报与验证码轰炸；让 Muse 在 Amazon 等强风控电商平台自动下单/抓取，撞上平台「权限墙」后会反向污染 Meta 主号信用；高频轮询额度或无间隔刷接口也会触发反机器人封锁。',
        action: '建议：关闭「自动批准 Skill」，对网页/外部动作保持人工确认；不要用 Muse 自动刷电商或爬虫；额度查询尽量依靠“对话顺带零开窗刷新”，避免短时间全库批量硬刷。',
      },
      {
        sev: 'high',
        tag: '高危 · 新号秒封',
        title: '4. 跳过 24～48 小时养号期直接拉满压榨',
        detail: '新注册、新首次登录或刚换设备/IP 的账号前 24～48 小时处于 Meta 严密观察窗。刚登录就立刻高并发跑 API、高频生图生视频或跑密集自动化任务，极易当场锁号。',
        action: '建议：开启「养号期保护」，新号前 24～48 小时仅轻度手工对话，老号池充足时避免把新号直接投入重负载轮转。',
      },
      {
        sev: 'high',
        tag: '高危 · 支付连坐',
        title: '5. 年龄验证黑卡、预付虚拟卡与跨号支付/账号中心关联',
        detail: 'Muse 要求 18+ 年龄校验（Visa/Mastercard $1 预授权或绑定老 FB/IG 号）。使用黑卡、无 KYC 预付虚拟卡、账单地区不符或预授权失败会直接触发欺诈封禁；多个号共用同一张信用卡、同一个手机号或挂进同一个 Meta Accounts Center，会产生多米诺骨牌式连坐封号。',
        action: '建议：未确认卡源合规前切勿随意绑卡；绝对不要跨号复用同一张卡、手机号或 Meta 账号中心；高价值主力号务必开启「🛡 仅手工自用」与 API 池物理隔离。',
      },
      {
        sev: 'medium',
        tag: '中/高危 · 申诉陷阱',
        title: '6. 触发「自拍视频活体认证（Video Selfie）」后反复硬冲申诉',
        detail: '当 IP 跳动或行为异常触发自拍视频验证时，短时间内反复重传视频、频繁点申诉或切不同 VPN 节点重登，会立刻升级为永久停用（Permanent Disable）并污染当前设备与 IP；非本人资料/批量号通过生物核验的概率极低。',
        action: '建议：主力实名号遇自拍验证只在原固定干净 IP/设备上规范提交一次并等待 24～72 小时；批量号/池子号一旦触发直接标记停用止损，切勿反复硬冲污染同节点其他号。',
      },
      {
        sev: 'medium',
        tag: '中危 · 源头风控',
        title: '7. 垃圾接码号段、批量成品号清扫与邀请码刷量连坐',
        detail: '被滥用的临时邮箱/廉价接码号段与同批机刷注册的成品号，会遭遇 Meta 定期批量清扫；在污染 IP 下用脚本批量互刷 Muse 48 小时邀请码 Token 奖励，会导致邀请人与被邀请人双向封禁。',
        action: '建议：不要拿批量低成本号当主力号存重要数据；严禁同 IP 互刷邀请码；做好「主力自用号 vs 可替换 API 号」分层管理。',
      },
    ];

    const goldenRules = [
      '主力号务必点开「🛡 仅手工自用」，彻底隔离 API 自动轮转与批量脚本。',
      '单节点多号共用时：每天新增登录 ≤ 3～5 个，同一时刻并发活跃 ≤ 3～5 个，切忌一口气连登几十个。',
      '账号地区、代理出口国家、浏览器时区与语言必须一致，绑定好后长期固定，绝不跨国来回跳。',
      '关闭 Muse 内的「自动批准 Skill」，远离电商自动下单/批量网页抓取等越权任务。',
      '新号老老实实度过 24～48 小时养号期，先轻度手工使用再逐步接入负载。',
      '尽量靠 API 对话结束后的「顺带零开窗查额度」更新余量，减少短时间批量硬刷额度。',
      '同一账号不要一边开可见浏览器一边跑 API（保持「窗口互斥保护」开启）。',
      '单号连续报错立即触发熔断冷却（默认 2 次冷却 30 分钟），遇风控切忌死磕重试。',
      '严禁跨号共用信用卡、手机号或 Meta Accounts Center，警惕无 KYC 虚拟卡验证失败。',
      '遇自拍验证切忌换节点反复提交申诉；主力号静待一次结果，批量号直接止损隔离。',
    ];

    const auditTabHtml = `
      <div class="audit-hero">
        <div class="audit-score ${scCls}">${sc}</div>
        <div style="flex:1">
          <div style="font-weight:800;font-size:15px">${sc >= 85 ? '隔离防护良好' : sc >= 65 ? '存在中度关联风险，建议优化' : '存在高危关联风险，建议立即处理'}</div>
          <div class="text-muted" style="font-size:12px;margin-top:4px">
            已登录活跃号 <b>${audit.logged_count}</b> 个 · 运行中独立窗口 <b>${audit.open_browser_count}</b> 个 · 检出风险 <b>${audit.risk_count}</b> 项（高危 ${audit.high_count} / 中危 ${audit.medium_count}）
          </div>
        </div>
      </div>
      ${findings.length ? findings.map(f => `
        <div class="audit-finding ${esc(f.severity)}">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
            <div style="font-weight:700;font-size:13px">
              <span class="badge ${f.severity === 'high' ? 'bad' : f.severity === 'medium' ? 'warn' : 'info'}" style="margin-right:6px">${f.severity === 'high' ? '高危' : f.severity === 'medium' ? '建议' : '提示'}</span>
              ${esc(f.title)}
            </div>
            <div style="display:flex;gap:6px">
              ${f.id === 'starred_api' ? `<button type="button" class="btn-primary btn-xs" data-fix-starred>一键全部设为仅自用</button>` : ''}
              ${(f.id === 'direct_multi' || f.id.startsWith('shared_proxy_') || f.id.startsWith('proxy_pool_cap_')) ? `<button type="button" class="btn-primary btn-xs" data-fix-proxy="${esc((f.accounts || []).map(x => x.id).join(','))}">批量 1对1 绑代理</button>` : ''}
            </div>
          </div>
          <div class="text-muted" style="font-size:12px;margin-top:5px;line-height:1.55">${esc(f.detail)}</div>
          <div style="display:flex;gap:5px;flex-wrap:wrap;margin-top:7px">
            ${(f.accounts || []).slice(0, 8).map(a => `<button type="button" class="badge mute mask-sensitive" style="border:none;cursor:pointer" data-open-env="${esc(a.id)}">${esc(a.label)}</button>`).join('')}
            ${(f.accounts || []).length > 8 ? `<span class="badge mute">…共 ${f.accounts.length} 个</span>` : ''}
          </div>
        </div>`).join('') : '<div class="hint" style="margin:0">✓ 未发现同 IP 关联、跨区代理或未分层风险，当前防护状态非常健康！</div>'}`;

    const guideTabHtml = `
      <div class="hint" style="margin:0 0 12px 0;line-height:1.6">
        <b>⚠️ 为什么要重视 Muse 风控？</b><br>
        Muse（muse.ai）深度接入 Meta 账号体系，风控规则融合了 <b>IP 信誉与登录速率、浏览器设备指纹关联图谱、Agent 自动化越权检测、年龄/支付风控</b> 四道防线。下方整理了全网实测的 <b>7 大核心封号诱因</b> 与 <b>10 条防封保号铁律</b>，供日常运营随时对照避坑。
      </div>
      <div style="display:flex;flex-direction:column;gap:8px">
        ${banCauses.map(c => `
          <div class="audit-finding ${c.sev}" style="margin:0">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div style="font-weight:700;font-size:13px">${esc(c.title)}</div>
              <span class="badge ${c.sev === 'high' ? 'bad' : 'warn'}">${esc(c.tag)}</span>
            </div>
            <div class="text-muted" style="font-size:12px;margin-top:5px;line-height:1.6">${esc(c.detail)}</div>
            <div style="font-size:12px;margin-top:6px;padding:6px 8px;border-radius:6px;background:rgba(16,185,129,.08);color:var(--text);line-height:1.5">
              <b>✅ 避坑做法：</b>${esc(c.action)}
            </div>
          </div>`).join('')}
      </div>
      <div class="preview-item" style="margin-top:12px">
        <div style="font-weight:800;font-size:13px;margin-bottom:8px">🛡 Muse Hub 防封保号 10 条铁律（建议收藏）</div>
        <ol style="margin:0;padding-left:18px;font-size:12px;line-height:1.75;color:var(--text)">
          ${goldenRules.map(r => `<li>${esc(r)}</li>`).join('')}
        </ol>
      </div>`;

    openModal({
      title: '🛡 防封健康体检 & Muse 封号全原因指南',
      wide: true,
      body: `
        <div class="seg mb-3" id="abModalSeg" style="width:100%;display:flex">
          <button type="button" data-ab-tab="audit" class="${initialTab !== 'guide' ? 'on' : ''}" style="flex:1">🩺 实时风险体检（${sc} 分 · ${audit.risk_count} 项）</button>
          <button type="button" data-ab-tab="guide" class="${initialTab === 'guide' ? 'on' : ''}" style="flex:1">📖 Muse 封号全原因与防封手册</button>
        </div>
        <div id="abPaneAudit" style="display:${initialTab !== 'guide' ? 'block' : 'none'}">${auditTabHtml}</div>
        <div id="abPaneGuide" style="display:${initialTab === 'guide' ? 'block' : 'none'}">${guideTabHtml}</div>`,
      footer: `
        <button class="btn-ghost" data-policy>调节防封护盾策略</button>
        <button class="btn-primary" data-close>完成</button>`,
      onMount(ov, closeFn) {
        ov.querySelector('[data-close]').onclick = closeFn;
        const paneAudit = ov.querySelector('#abPaneAudit');
        const paneGuide = ov.querySelector('#abPaneGuide');
        ov.querySelectorAll('[data-ab-tab]').forEach(btn => {
          btn.onclick = () => {
            const tab = btn.dataset.abTab;
            ov.querySelectorAll('[data-ab-tab]').forEach(b => b.classList.toggle('on', b === btn));
            if (paneAudit) paneAudit.style.display = tab === 'audit' ? 'block' : 'none';
            if (paneGuide) paneGuide.style.display = tab === 'guide' ? 'block' : 'none';
          };
        });
        ov.querySelector('[data-policy]').onclick = () => {
          closeFn();
          goPage('dashboard');
          history.replaceState({}, '', '#dashboard');
          setTimeout(() => $('antibanPolicyCard')?.scrollIntoView({ behavior: 'smooth', block: 'center' }), 100);
        };
        ov.querySelectorAll('[data-open-env]').forEach(btn => {
          btn.onclick = () => { closeFn(); Accounts.openEnvironment(btn.dataset.openEnv); };
        });
        const fixStar = ov.querySelector('[data-fix-starred]');
        if (fixStar) {
          fixStar.onclick = async () => {
            const f = findings.find(x => x.id === 'starred_api');
            const ids = (f?.accounts || []).map(x => x.id);
            if (!ids.length) return;
            await api('/admin/accounts/batch', {
              method: 'POST',
              body: JSON.stringify({ ids, action: 'set_allow_api', allow_api: false }),
            });
            toast(`✓ 已将 ${ids.length} 个收藏主力号设为仅手工自用`, 'ok');
            closeFn();
            Accounts.load();
          };
        }
        ov.querySelectorAll('[data-fix-proxy]').forEach(btn => {
          btn.onclick = () => {
            const ids = (btn.dataset.fixProxy || '').split(',').filter(Boolean);
            closeFn();
            Accounts.batchMode = true;
            Accounts.selectedIds = new Set(ids);
            Accounts.render();
            Accounts.batchAssignProxies();
          };
        });
      },
    });
  },

  async syncBrowser(id) {
    try {
      const r = await api(`/admin/accounts/${id}/browser/sync`, { method: 'POST' });
      toast('✓ ' + (r.message || '已同步'), 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('同步失败：' + e.message, 'bad');
    }
  },

  async closeBrowser(id) {
    try {
      const r = await api(`/admin/accounts/${id}/browser/close`, { method: 'POST' });
      toast(r.synced ? '✓ 已同步 Cookie 并关闭窗口' : '已关闭浏览器窗口', 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('关闭失败：' + e.message, 'bad');
    }
  },

  reloginQuick(id) {
    const acc = State.accounts.find(a => a.id === id) || {};
    QuickLogin.open({
      accountId: id,
      label: acc.label || '',
      remark: acc.remark || '',
      color: acc.color || '',
    });
  },

  async sessionCheck(id) {
    toast('正在轻量检查 /api/session…');
    try {
      const r = await api(`/admin/accounts/${id}/session-check?wake_vm=false`, { method: 'POST' });
      toast((r.ok ? '✓ ' : '⚠️ ') + (r.message || '完成'), r.ok ? 'ok' : 'warn');
      reloadActiveViews();
    } catch (e) {
      toast('检测失败：' + e.message, 'bad');
    }
  },

  async refreshAll() {
    toast('正在批量查询全部启用账号额度…', 'warn');
    try {
      const r = await api('/admin/quota/refresh-all', { method: 'POST' });
      toast(`✓ ${r.message}`, r.fail_count ? 'warn' : 'ok');
    } catch (e) {
      toast('刷新失败：' + e.message, 'bad');
    }
    this.load();
  },

  async closeAllBrowsers() {
    try {
      const r = await api('/admin/browsers/close-all', { method: 'POST' });
      toast(`✓ 已关闭 ${r.closed} 个独立窗口（自动同步 ${r.synced} 个 Cookie）`, 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('操作失败：' + e.message, 'bad');
    }
  },

  async openEnvironment(id) {
    const acc = State.accounts.find(a => a.id === id) || {};
    let env;
    try {
      env = await api(`/admin/accounts/${id}/environment`);
    } catch (e) {
      return toast('读取独立环境信息失败：' + e.message, 'bad');
    }
    const fp = env.fingerprint || {};
    const ps = env.proxy_status || {};
    const iso = acc.isolation || {};
    const isoTip = iso.level === 'high'
      ? '✓ 已具备强防关联隔离：独立物理 Profile 目录 + 专属设备指纹 + 独立出口代理 + WebRTC 防泄露。'
      : iso.level === 'warn'
        ? `⚠️ 防关联提醒：${iso.label}。建议为每个账号配置独立不同节点代理，避免多号共用同一出口 IP。`
        : '🔒 本地存储与浏览器指纹已完全独立；如需跨号网络隔离（防同 IP 关联），建议绑定独立代理节点。';

    openModal({
      title: `独立防关联浏览器环境：${env.email || env.label}`,
      wide: true,
      body: `
        <div class="hint mb-3">${esc(isoTip)}</div>
        <div class="preview-item">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
            <div>
              <div style="font-weight:700;font-size:13.5px">隔离身份与运行状态</div>
              <div class="text-muted mono" style="font-size:11px;margin-top:2px">${esc(env.profile_dir)}</div>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              <span class="badge ${env.is_open ? 'ok' : 'mute'}">${env.is_open ? `运行中 (PID ${env.pid})` : '未启动'}</span>
              <span class="badge info">本地缓存 ${esc(fmtBytes(env.profile_size_bytes || 0))}</span>
            </div>
          </div>
          <div class="env-spec-grid">
            <div class="env-spec-item"><div class="env-spec-label">专属指纹 ID</div><div class="env-spec-val">${esc(fp.fp_id || '—')}</div></div>
            <div class="env-spec-item"><div class="env-spec-label">时区 / 语言（按节点匹配）</div><div class="env-spec-val">${esc(fp.timezone || '—')} · ${esc(fp.locale || '—')}</div></div>
            <div class="env-spec-item"><div class="env-spec-label">分辨率 / 窗口尺寸</div><div class="env-spec-val">${fp.screen_width || '—'}×${fp.screen_height || '—'} (窗 ${fp.window_width || '—'}×${fp.window_height || '—'})</div></div>
            <div class="env-spec-item"><div class="env-spec-label">硬件隔离（CPU / 内存）</div><div class="env-spec-val">${fp.hardware_concurrency || '—'} 核 · ${fp.device_memory || '—'} GB · 防 WebRTC 泄露</div></div>
            <div class="env-spec-item" style="grid-column:1/-1"><div class="env-spec-label">WebGL 渲染器伪装</div><div class="env-spec-val" style="font-size:11.5px">${esc(fp.webgl_renderer || '—')}</div></div>
            <div class="env-spec-item" style="grid-column:1/-1">
              <div class="env-spec-label">独立网络代理与出口校验</div>
              <div class="env-spec-val" style="font-size:12px">
                ${env.proxy && env.proxy.server ? esc(env.proxy.server) : '未绑定独立代理（走本机默认网络）'}
                ${ps.exit_ip ? ` · 出口 IP ${esc(ps.exit_ip)}${ps.exit_country ? ` (${esc(ps.exit_country)})` : ''}` : ''}
              </div>
            </div>
            <div class="env-spec-item" style="grid-column:1/-1">
              <div class="env-spec-label">账号分层与防封状态</div>
              <div class="env-spec-val" style="font-size:12px;display:flex;gap:8px;flex-wrap:wrap;align-items:center">
                <span class="badge ${env.allow_api === false ? 'info' : 'ok'}">${env.allow_api === false ? '🛡 仅手工自用（API 隔离）' : '⚡ 允许参与 API 调度'}</span>
                ${env.warmup_active ? `<span class="badge warn">🌱 养号观察期（剩 ${env.warmup_hours_left}h）</span>` : ''}
                ${env.cooldown_active ? `<span class="badge bad">🧊 熔断冷却中（剩 ${env.cooldown_minutes_left}m）</span>` : ''}
              </div>
            </div>
          </div>
          ${(env.events && env.events.length) ? `
            <div style="margin-top:12px">
              <div class="env-spec-label">最近操作与风控事件溯源（最近 ${env.events.length} 条）</div>
              <div class="event-timeline">
                ${env.events.map(ev => `
                  <div class="event-row">
                    <span>${esc(ev.text)}</span>
                    <span class="mono text-muted" style="flex-shrink:0">${fmtTime(ev.ts)}</span>
                  </div>`).join('')}
              </div>
            </div>` : ''}
        </div>`,
      footer: `
        <button class="btn-danger" data-reset>清空缓存并换新指纹</button>
        <button class="btn-ghost" data-allowapi>${env.allow_api === false ? '允许参与 API' : '设为仅手工自用'}</button>
        ${env.cooldown_active ? `<button class="btn-ghost" data-clearcd>解除冷却</button>` : ''}
        <button class="btn-ghost" data-regen>换新指纹</button>
        <button class="btn-ghost" data-proxy>独立代理</button>
        <button class="btn-ghost" data-cancel>关闭</button>
        <button class="btn-primary" data-open>${env.is_open ? '切到独立窗口' : (acc.pending ? '独立窗口去登录' : '打开独立浏览器')}</button>`,
      onMount(ov, closeFn) {
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-proxy]').onclick = () => { closeFn(); Accounts.openProxy(id); };
        ov.querySelector('[data-allowapi]').onclick = async () => { closeFn(); await Accounts.toggleAllowApi(id); };
        const ccd = ov.querySelector('[data-clearcd]');
        if (ccd) ccd.onclick = async () => { closeFn(); await Accounts.clearCooldown(id); };
        ov.querySelector('[data-open]').onclick = () => {
          closeFn();
          if (acc.pending && !env.is_open) Accounts.reloginQuick(id);
          else Accounts.openBrowser(id);
        };
        ov.querySelector('[data-regen]').onclick = async () => {
          try {
            const r = await api(`/admin/accounts/${id}/fingerprint/regenerate`, {
              method: 'POST',
              body: JSON.stringify({}),
            });
            toast('✓ ' + (r.message || '已更换新指纹'), 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('更换失败：' + e.message, 'bad');
          }
        };
        ov.querySelector('[data-reset]').onclick = async () => {
          if (!await confirmDialog('确定关闭该账号窗口、彻底清空其独立 Chrome 本地缓存目录并更换一套全新设备指纹？（账号密码/Cookie 记录仍保留）', { danger: true, title: '重置独立浏览器环境' })) return;
          try {
            const r = await api(`/admin/accounts/${id}/environment/reset`, {
              method: 'POST',
              body: JSON.stringify({ regenerate_fp: true, clear_cookies: false }),
            });
            toast('✓ ' + (r.message || '独立环境已重置'), 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('重置失败：' + e.message, 'bad');
          }
        };
      },
    });
  },

  _collectExistingProxies(excludeAccountId = null) {
    const map = new Map();
    for (const a of (State.accounts || [])) {
      const p = a.proxy || {};
      const srv = (p.server || '').trim();
      if (!srv) continue;
      const key = `${srv.toLowerCase()}|${p.username || ''}|${p.use_front_proxy ? '1' : '0'}`;
      if (!map.has(key)) {
        const ps = a.proxy_status || {};
        map.set(key, {
          server: srv,
          username: p.username || '',
          has_password: Boolean(p.has_password),
          use_front_proxy: Boolean(p.use_front_proxy),
          source_account_id: a.id,
          count: 1,
          exit_country: ps.exit_country || '',
          exit_ip: ps.exit_ip || '',
          sample_label: a.email || a.label || a.id,
        });
      } else {
        const item = map.get(key);
        item.count += 1;
        if (excludeAccountId && item.source_account_id === excludeAccountId && a.id !== excludeAccountId) {
          item.source_account_id = a.id;
        }
      }
    }
    return Array.from(map.values()).sort((x, y) => y.count - x.count);
  },

  openSharedProxyModal(initialIds = null, initialSourceAccountId = null, initialProxyObj = null) {
    const allAccounts = State.accounts || [];
    if (!allAccounts.length) return toast('账号库为空，请先添加账号', 'warn');

    const chosen = new Set(
      Array.isArray(initialIds) && initialIds.length
        ? initialIds
        : Array.from(this.selectedIds || [])
    );
    const presets = this._collectExistingProxies();
    let activeSourceId = initialSourceAccountId || '';
    let lastTestedStatus = null;

    const initServer = (initialProxyObj && initialProxyObj.server)
      || (activeSourceId ? ((allAccounts.find(a => a.id === activeSourceId)?.proxy) || {}).server || '' : '');
    const initUser = (initialProxyObj && initialProxyObj.username)
      || (activeSourceId ? ((allAccounts.find(a => a.id === activeSourceId)?.proxy) || {}).username || '' : '');
    const initHasPass = Boolean(
      activeSourceId && ((allAccounts.find(a => a.id === activeSourceId)?.proxy) || {}).has_password
    );

    const presetHtml = presets.length
      ? `<div class="preview-item mb-3">
          <div style="font-size:12px;font-weight:700;margin-bottom:6px">♻️ 一键复用已有账号的独立代理（自动继承已保存密码）</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap" id="spPresetList">
            ${presets.map(pr => `
              <button type="button" class="${activeSourceId === pr.source_account_id ? 'btn-primary' : 'btn-ghost'} btn-xs sp-preset-btn"
                data-src="${esc(pr.source_account_id)}" data-srv="${esc(pr.server)}" data-usr="${esc(pr.username)}" data-haspw="${pr.has_password ? '1' : '0'}">
                🌐 ${esc(pr.server)}${pr.exit_country ? ` [${esc(pr.exit_country)}]` : ''} · ${pr.count}号在用
              </button>`).join('')}
          </div>
        </div>`
      : '';

    openModal({
      title: '多账号共用同一个独立代理',
      wide: true,
      body: `
        <div class="hint mb-3">
          可勾选任意多个账号统一绑定到<b>同一条独立代理节点</b>（支持 <code>socks5://user:pass@host:port</code>、<code>http://user:pass@host:port</code> 或复用已有节点）。这些账号的自动登录、独立浏览器窗口、查额度与 API 请求都会统一走此代理。
        </div>
        ${presetHtml}
        <div class="form-group mb-2">
          <label>独立代理地址（支持直接粘贴含账密的完整 URL）</label>
          <input type="text" id="spServer" value="${esc(initServer)}" placeholder="socks5://user:pass@host:1080 或 http://127.0.0.1:7897">
        </div>
        <div class="form-row mb-2">
          <div class="form-group">
            <label>用户名（可选，粘贴完整 URL 时可留空）</label>
            <input type="text" id="spUser" value="${esc(initUser)}" autocomplete="off">
          </div>
          <div class="form-group">
            <label>密码（可选）</label>
            <input type="password" id="spPass" placeholder="${initHasPass ? '••••••（已从复用节点继承密码）' : ''}" autocomplete="new-password">
          </div>
        </div>
        <div id="spTestRes" class="hint mb-3">填写或选择代理后，可先点下方「测试连通性」核验出口 IP 与国家，再一键下发。</div>
        <div id="spRiskWarn" class="audit-finding high mb-3" style="display:${chosen.size > 5 ? 'block' : 'none'};margin-top:0">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
            <div style="font-weight:700;font-size:12px">⚠️ 同代理高密度风控提醒（当前已选 <span id="spRiskCnt">${chosen.size}</span> 个账号）</div>
            <button type="button" class="btn-ghost btn-xs" id="spOpenGuideBtn">📖 查看 Muse 封号原因手册</button>
          </div>
          <div class="text-muted" style="font-size:12px;margin-top:4px;line-height:1.55">
            提前分配代理本身不触发风控，但同一出口 IP <b>严禁一口气批量登录或同时活跃超过 3～5 个号</b>（极易触发成批自拍视频验证与连坐封号）。请务必<b>分批错峰登录（单日 ≤ 3～5 个）</b>，并在使用中控制同时活跃数；高价值主力号建议使用独享住宅 IP。
          </div>
        </div>

        <div class="preview-item">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin-bottom:8px">
            <div style="font-size:13px;font-weight:700">选择要使用此独立代理的账号（已选 <span id="spSelCnt">${chosen.size}</span> / ${allAccounts.length}）</div>
            <div style="display:flex;gap:5px;flex-wrap:wrap">
              <button type="button" class="btn-ghost btn-xs" id="spPickAll">全选当前</button>
              <button type="button" class="btn-ghost btn-xs" id="spPickPending">仅待登录</button>
              <button type="button" class="btn-ghost btn-xs" id="spPickNoProxy">仅未绑代理</button>
              <button type="button" class="btn-ghost btn-xs" id="spPickNone">清空</button>
            </div>
          </div>
          <input type="text" id="spSearch" placeholder="按邮箱、备注、地区（如 JP）或当前代理筛选账号…" style="margin-bottom:8px">
          <div id="spAccList" style="max-height:240px;overflow:auto;display:flex;flex-direction:column;gap:4px"></div>
        </div>`,
      footer: `
        <button class="btn-danger" data-clear-all title="清除已勾选账号的独立代理配置">批量移除代理</button>
        <button class="btn-ghost" data-test>测试连通性</button>
        <button class="btn-ghost" data-cancel>取消</button>
        <button class="btn-primary" data-apply>应用到已选 (<span id="spBtnCnt">${chosen.size}</span>) 个账号</button>`,
      onMount(ov, closeFn) {
        const srvEl = ov.querySelector('#spServer');
        const usrEl = ov.querySelector('#spUser');
        const pwdEl = ov.querySelector('#spPass');
        const resBox = ov.querySelector('#spTestRes');
        const searchEl = ov.querySelector('#spSearch');
        const listEl = ov.querySelector('#spAccList');
        const selCntEl = ov.querySelector('#spSelCnt');
        const btnCntEl = ov.querySelector('#spBtnCnt');
        const riskWarnEl = ov.querySelector('#spRiskWarn');
        const riskCntEl = ov.querySelector('#spRiskCnt');
        const guideBtn = ov.querySelector('#spOpenGuideBtn');
        if (guideBtn) {
          guideBtn.onclick = () => {
            closeFn();
            Accounts.openAntiBanGuide();
          };
        }

        const markCustom = () => {
          activeSourceId = '';
          lastTestedStatus = null;
          ov.querySelectorAll('.sp-preset-btn').forEach(b => {
            b.classList.remove('btn-primary');
            b.classList.add('btn-ghost');
          });
          if (pwdEl && pwdEl.placeholder.includes('继承')) pwdEl.placeholder = '';
        };
        srvEl.addEventListener('input', markCustom);
        usrEl.addEventListener('input', markCustom);
        pwdEl.addEventListener('input', markCustom);

        ov.querySelectorAll('.sp-preset-btn').forEach(btn => {
          btn.onclick = () => {
            activeSourceId = btn.dataset.src || '';
            srvEl.value = btn.dataset.srv || '';
            usrEl.value = btn.dataset.usr || '';
            pwdEl.value = '';
            pwdEl.placeholder = btn.dataset.haspw === '1' ? '••••••（将自动继承已保存密码）' : '';
            lastTestedStatus = null;
            ov.querySelectorAll('.sp-preset-btn').forEach(b => {
              const on = b === btn;
              b.classList.toggle('btn-primary', on);
              b.classList.toggle('btn-ghost', !on);
            });
            resBox.textContent = `已选择复用代理 ${srvEl.value}（密码将由后端安全继承）。`;
          };
        });

        const getVisible = () => {
          const q = (searchEl.value || '').trim().toLowerCase();
          return allAccounts.filter(a => {
            if (!q) return true;
            const hay = [a.email, a.label, a.remark, a.region_hint, (a.proxy || {}).server, ...(a.tags || [])].join(' ').toLowerCase();
            return hay.includes(q);
          });
        };

        const syncCounts = () => {
          if (selCntEl) selCntEl.textContent = chosen.size;
          if (btnCntEl) btnCntEl.textContent = chosen.size;
          if (riskCntEl) riskCntEl.textContent = chosen.size;
          if (riskWarnEl) riskWarnEl.style.display = chosen.size > 5 ? 'block' : 'none';
        };

        const renderList = () => {
          const vis = getVisible();
          if (!vis.length) {
            listEl.innerHTML = '<div class="text-muted" style="padding:12px;text-align:center;font-size:12px">没有匹配的账号</div>';
            syncCounts();
            return;
          }
          listEl.innerHTML = vis.map(a => {
            const checked = chosen.has(a.id);
            const curSrv = (a.proxy || {}).server || '';
            return `<label style="display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 8px;border-radius:8px;cursor:pointer;border:1px solid var(--border);background:${checked ? 'rgba(99,102,241,.08)' : 'transparent'}">
              <div style="display:flex;align-items:center;gap:8px;min-width:0">
                <input type="checkbox" data-aid="${esc(a.id)}" ${checked ? 'checked' : ''} style="width:15px;height:15px;flex-shrink:0">
                <span class="mono" style="font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(a.email || a.label || a.id)}</span>
                ${a.region_hint ? `<span class="badge warn" style="font-size:10px">${esc(a.region_hint)}</span>` : ''}
                ${a.pending ? '<span class="badge mute" style="font-size:10px">待登录</span>' : '<span class="badge ok" style="font-size:10px">已登录</span>'}
              </div>
              <span class="text-muted mono" style="font-size:11px;flex-shrink:0">${curSrv ? esc(curSrv) : '直连'}</span>
            </label>`;
          }).join('');
          listEl.querySelectorAll('input[type="checkbox"][data-aid]').forEach(cb => {
            cb.onchange = () => {
              const aid = cb.dataset.aid;
              if (cb.checked) chosen.add(aid);
              else chosen.delete(aid);
              cb.closest('label').style.background = cb.checked ? 'rgba(99,102,241,.08)' : 'transparent';
              syncCounts();
            };
          });
          syncCounts();
        };

        searchEl.oninput = renderList;
        ov.querySelector('#spPickAll').onclick = () => { getVisible().forEach(a => chosen.add(a.id)); renderList(); };
        ov.querySelector('#spPickPending').onclick = () => { chosen.clear(); getVisible().filter(a => a.pending).forEach(a => chosen.add(a.id)); renderList(); };
        ov.querySelector('#spPickNoProxy').onclick = () => { chosen.clear(); getVisible().filter(a => !(a.proxy && a.proxy.server)).forEach(a => chosen.add(a.id)); renderList(); };
        ov.querySelector('#spPickNone').onclick = () => { chosen.clear(); renderList(); };
        renderList();

        const buildPayload = () => {
          if (activeSourceId) {
            return { source_account_id: activeSourceId };
          }
          const server = srvEl.value.trim();
          const username = usrEl.value.trim();
          const password = pwdEl.value;
          if (!server) return null;
          const proxy = { server };
          if (username) proxy.username = username;
          if (password !== '') proxy.password = password;
          return { proxy };
        };

        ov.querySelector('[data-cancel]').onclick = closeFn;

        ov.querySelector('[data-test]').onclick = async () => {
          const pl = buildPayload();
          if (!pl) return toast('请先输入代理地址或点击上方已有代理', 'warn');
          resBox.textContent = '正在测试代理出口连通性与归属地区…';
          try {
            const r = await api('/admin/proxy/test', {
              method: 'POST',
              body: JSON.stringify(pl),
            });
            lastTestedStatus = r.proxy_reachable ? r : null;
            resBox.innerHTML = `${r.proxy_reachable ? '✓ 代理可达' : '✗ 代理不可达'}${r.exit_ip ? ` · 出口 IP: <b>${esc(r.exit_ip)}</b>` : ''}${r.exit_country ? ` <span class="badge ok">${esc(r.exit_country)}</span>` : ''}<br>${esc(r.message || '')}`;
            toast(r.ok ? '✓ 代理检测通过' : '代理检测未通过', r.ok ? 'ok' : 'warn');
          } catch (e) {
            lastTestedStatus = null;
            resBox.textContent = '测试出错：' + e.message;
            toast('测试失败：' + e.message, 'bad');
          }
        };

        ov.querySelector('[data-apply]').onclick = async () => {
          const ids = Array.from(chosen);
          if (!ids.length) return toast('请至少勾选 1 个账号', 'warn');
          const pl = buildPayload();
          if (!pl) return toast('请先输入一条独立代理地址或点选已有代理', 'warn');
          try {
            const body = { ids, action: 'assign_shared_proxy', ...pl };
            if (lastTestedStatus) body.proxy_status = lastTestedStatus;
            const r = await api('/admin/accounts/batch', {
              method: 'POST',
              body: JSON.stringify(body),
            });
            const skipTip = (r.skipped_busy && r.skipped_busy.length) ? `（另有 ${r.skipped_busy.length} 个忙碌中已跳过）` : '';
            toast(`✓ 已为 ${r.affected} 个账号绑定同一个独立代理${skipTip}`, 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('绑定失败：' + e.message, 'bad');
          }
        };

        ov.querySelector('[data-clear-all]').onclick = async () => {
          const ids = Array.from(chosen);
          if (!ids.length) return toast('请先勾选要移除代理的账号', 'warn');
          if (!await confirmDialog(`确定移除已选 ${ids.length} 个账号的独立代理配置并恢复默认网络？`, { danger: true, title: '批量移除独立代理' })) return;
          try {
            const r = await api('/admin/accounts/batch', {
              method: 'POST',
              body: JSON.stringify({ ids, action: 'clear_proxy' }),
            });
            toast(`✓ 已移除 ${r.affected} 个账号的独立代理`, 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('操作失败：' + e.message, 'bad');
          }
        };
      },
    });
  },

  batchAssignProxies() {
    const ids = Array.from(this.selectedIds);
    if (!ids.length) return toast('请先勾选账号', 'warn');
    openModal({
      title: `批量 1 对 1 绑定独立代理（已选 ${ids.length} 个账号）`,
      wide: true,
      body: `
        <div class="hint mb-3">
          每行粘贴 1 条代理链接（支持 <code>socks5://user:pass@host:port</code> 或 <code>http://host:port</code>），将按顺序 <b>1 对 1</b> 分配给选中的 ${ids.length} 个账号，实现独立出口 IP 防关联。
        </div>
        <div class="preview-item mb-3">
          <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap">
            <div style="font-size:12px"><b>⚡ 零成本 Clash / Mihomo 本地多端口分流生成：</b></div>
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
              <select id="bpProto" style="width:92px;padding:4px 6px;font-size:12px">
                <option value="socks5">socks5</option>
                <option value="http">http</option>
              </select>
              <input type="number" id="bpStartPort" value="1081" min="1024" max="65000" style="width:90px;padding:4px 8px;font-size:12px" title="起始本地端口">
              <button type="button" class="btn-ghost btn-xs" id="bpGenLocal">生成 ${ids.length} 个连续端口</button>
              <button type="button" class="btn-ghost btn-xs" id="bpCopyClash">复制 Clash YAML</button>
            </div>
          </div>
        </div>
        <textarea id="bpLines" class="paste-area" style="min-height:170px" placeholder="socks5://user:pass@jp1.example.com:1080\nsocks5://user:pass@jp2.example.com:1080"></textarea>
        <div id="bpCountHint" class="text-muted mt-2" style="font-size:12px">已输入 0 条 / 选中 ${ids.length} 个账号</div>`,
      footer: '<button class="btn-ghost" data-cancel>取消</button><button class="btn-primary" data-ok>一键 1对1 绑定</button>',
      onMount(ov, closeFn) {
        const ta = ov.querySelector('#bpLines');
        const hint = ov.querySelector('#bpCountHint');
        const updateCnt = () => {
          const lines = ta.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
          hint.textContent = `已输入 ${lines.length} 条代理 / 选中 ${ids.length} 个账号（本次将绑定前 ${Math.min(lines.length, ids.length)} 个）`;
        };
        ta.oninput = updateCnt;
        ov.querySelector('#bpGenLocal').onclick = () => {
          const proto = ov.querySelector('#bpProto').value || 'socks5';
          const start = parseInt(ov.querySelector('#bpStartPort').value, 10) || 1081;
          const gen = ids.map((_, i) => `${proto}://127.0.0.1:${start + i}`);
          ta.value = gen.join('\n');
          updateCnt();
          toast(`✓ 已生成 ${gen.length} 条本地分流端口，确认后即可一键绑定`, 'ok');
        };
        ov.querySelector('#bpCopyClash').onclick = () => {
          const start = parseInt(ov.querySelector('#bpStartPort').value, 10) || 1081;
          const yaml = 'listeners:\n' + ids.map((_, i) =>
            `  - name: muse-${i + 1}\n    type: mixed\n    port: ${start + i}\n    listen: 127.0.0.1\n    proxy: 请替换为节点${i + 1}名称`
          ).join('\n');
          Accounts.copyText(yaml, 'Clash/Mihomo 多端口 listeners 配置已复制');
        };
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-ok]').onclick = async () => {
          const proxies = ta.value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
          if (!proxies.length) return toast('请至少粘贴 1 条代理链接', 'warn');
          try {
            const r = await api('/admin/accounts/batch', {
              method: 'POST',
              body: JSON.stringify({ ids, action: 'assign_proxies', proxies }),
            });
            toast(`✓ 已为 ${r.affected} 个账号完成 1 对 1 独立代理绑定`, 'ok');
            closeFn();
            Accounts.load();
          } catch (e) {
            toast('绑定失败：' + e.message, 'bad');
          }
        };
        setTimeout(() => ta.focus(), 100);
      },
    });
  },

  async quota(id) {
    if (this.quotaLoadingIds.has(id)) return;
    this.quotaLoadingIds.add(id);
    this.render();
    toast('正在独立隔离环境中读取最新额度…');
    try {
      const q = await api(`/admin/accounts/${id}/quota`, { method: 'POST' });
      if (q.found) {
        const extra = q.extra_left_text || q.extra_left ? ` · 额外 ${q.extra_left_text || q.extra_left}` : '';
        toast(`✓ 额度：${q.plan || '已读取'} · 本周剩 ${q.weekly_remaining_pct ?? '?'}%${extra}`, 'ok');
      } else {
        toast('未读到额度数据', 'warn');
      }
      await reloadActiveViews();
    } catch (e) {
      toast('查询失败：' + e.message, 'bad');
    } finally {
      this.quotaLoadingIds.delete(id);
      this.render();
    }
  },

  async invite(id) {
    toast('正在读取邀请余额…');
    try {
      const r = await api(`/admin/accounts/${id}/invite`, { method: 'POST' });
      if (r.found) {
        const bits = [];
        if (r.credit_amount != null) bits.push('$' + r.credit_amount);
        if (r.credit_count != null) bits.push(r.credit_count + ' 积分');
        if (r.invited_count != null) bits.push('已邀 ' + r.invited_count + ' 人');
        toast('邀请余额：' + (bits.join('，') || '已读取'), 'ok');
      } else {
        toast(r.reason || '没读到邀请余额', 'warn');
      }
      reloadActiveViews();
    } catch (e) {
      toast('读取失败：' + e.message, 'bad');
    }
  },

  openProxy(id) {
    const acc = State.accounts.find(a => a.id === id) || {};
    const cur = acc.proxy || {};
    const ps = acc.proxy_status || {};
    const presets = this._collectExistingProxies(id).filter(pr => pr.source_account_id !== id);
    let reuseSourceId = '';
    const presetHtml = presets.length
      ? `<div class="preview-item mb-3">
          <div style="font-size:12px;font-weight:700;margin-bottom:6px">♻️ 快速复用其他账号的独立代理（自动继承密码）</div>
          <div style="display:flex;gap:6px;flex-wrap:wrap">
            ${presets.map(pr => `
              <button type="button" class="btn-ghost btn-xs px-reuse-btn"
                data-src="${esc(pr.source_account_id)}" data-srv="${esc(pr.server)}" data-usr="${esc(pr.username)}" data-haspw="${pr.has_password ? '1' : '0'}" data-front="${pr.use_front_proxy ? '1' : '0'}">
                🌐 ${esc(pr.server)}${pr.use_front_proxy ? ' [二级中转]' : ''}${pr.exit_country ? ` [${esc(pr.exit_country)}]` : ''} · ${pr.count}号在用
              </button>`).join('')}
          </div>
        </div>`
      : '';
    openModal({
      title: `独立代理设置：${acc.label || id}`,
      wide: true,
      body: `
        <div class="hint mb-3">
          支持 HTTP 与 SOCKS5 / SOCKS5h（支持直接粘贴含账密的完整代理链接）。用户名/密码支持 <code>{account}</code> 动态会话模板（例如 Resin 代理填 <code>user-session-{account}</code>，自动按账号 ID 绑定独立粘性出口 IP）。失败绝不回退直连。
        </div>
        ${presetHtml}
        <div class="form-group mb-3">
          <label>代理地址（可直接粘贴完整 URL）</label>
          <input type="text" id="pxServer" value="${esc(cur.server || '')}" placeholder="socks5://user-session-{account}:pass@host:1080 或 http://host:8080">
        </div>
        <div class="form-row">
          <div class="form-group">
            <label>用户名（可选，支持 {account} 模板）</label>
            <input type="text" id="pxUser" value="${esc(cur.username || '')}" autocomplete="off">
          </div>
          <div class="form-group">
            <label>密码（留空且地址/用户名不变时保留原密码）</label>
            <input type="password" id="pxPass" placeholder="${cur.has_password ? '••••••（已保存）' : ''}" autocomplete="new-password">
          </div>
        </div>
        <div class="form-group mt-2">
          <label style="display:flex;align-items:center;gap:8px;cursor:pointer;margin:0">
            <input type="checkbox" id="pxUseFront" style="width:auto" ${cur.use_front_proxy ? 'checked' : ''}>
            <span>经「设置 → 全局前置中转代理」二级链式转发（前置 → 本落地代理）</span>
          </label>
        </div>
        <div id="pxResult" class="mt-3 hint">${ps.checked_at ? `上次检测：${ps.proxy_reachable ? '✓ 已连通' : '✗ 未通过'}${ps.exit_ip ? ' · 出口 IP ' + esc(ps.exit_ip) : ''} · ${esc(ps.message || '')}` : '当前尚未测试连通性'}</div>`,
      footer: `
        <button class="btn-danger" data-clear ${cur.server ? '' : 'hidden'}>移除代理</button>
        <button class="btn-ghost" data-share-multi title="将此独立代理同时应用到多个账号">🌐 多号共用…</button>
        <button class="btn-ghost" data-test>测试连通性</button>
        <button class="btn-ghost" data-cancel>取消</button>
        <button class="btn-primary" data-save>保存代理</button>`,
      onMount(ov, closeFn) {
        const srvEl = ov.querySelector('#pxServer');
        const usrEl = ov.querySelector('#pxUser');
        const pwdEl = ov.querySelector('#pxPass');
        const frontEl = ov.querySelector('#pxUseFront');
        const clearReuse = () => {
          reuseSourceId = '';
          ov.querySelectorAll('.px-reuse-btn').forEach(b => {
            b.classList.remove('btn-primary');
            b.classList.add('btn-ghost');
          });
        };
        srvEl.addEventListener('input', clearReuse);
        usrEl.addEventListener('input', clearReuse);
        pwdEl.addEventListener('input', clearReuse);
        if (frontEl) frontEl.addEventListener('change', clearReuse);

        ov.querySelectorAll('.px-reuse-btn').forEach(btn => {
          btn.onclick = () => {
            reuseSourceId = btn.dataset.src || '';
            srvEl.value = btn.dataset.srv || '';
            usrEl.value = btn.dataset.usr || '';
            pwdEl.value = '';
            pwdEl.placeholder = btn.dataset.haspw === '1' ? '••••••（将自动继承已保存密码）' : '';
            ov.querySelectorAll('.px-reuse-btn').forEach(b => {
              const on = b === btn;
              b.classList.toggle('btn-primary', on);
              b.classList.toggle('btn-ghost', !on);
            });
          };
        });

        const buildProxyObj = () => {
          const server = srvEl.value.trim();
          const username = usrEl.value.trim();
          const password = pwdEl.value;
          const use_front_proxy = Boolean(frontEl && frontEl.checked);
          if (!server) return null;
          const obj = { server, use_front_proxy };
          if (username) obj.username = username;
          if (password !== '') obj.password = password;
          return obj;
        };
        const resBox = ov.querySelector('#pxResult');
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-share-multi]').onclick = () => {
          const p = buildProxyObj();
          const srcId = reuseSourceId || (cur.server && p && p.server === cur.server && (p.username || '') === (cur.username || '') && !p.password ? id : null);
          closeFn();
          Accounts.openSharedProxyModal([id], srcId, srcId ? null : p);
        };
        ov.querySelector('[data-test]').onclick = async () => {
          if (reuseSourceId) {
            resBox.textContent = '正在测试所选复用代理的出口 IP 与连通性…';
            try {
              const r = await api('/admin/proxy/test', {
                method: 'POST',
                body: JSON.stringify({ source_account_id: reuseSourceId }),
              });
              resBox.innerHTML = `${r.proxy_reachable ? '✓ 代理可达' : '✗ 代理不可达'}${r.exit_ip ? ` · 出口 IP: <b>${esc(r.exit_ip)}</b>` : ''}${r.exit_country ? ` <span class="badge ok">${esc(r.exit_country)}</span>` : ''}<br>${esc(r.message || '')}`;
              toast(r.ok ? '✓ 代理检测通过' : '代理检测未通过', r.ok ? 'ok' : 'warn');
            } catch (e) {
              resBox.textContent = '测试出错：' + e.message;
              toast('测试失败：' + e.message, 'bad');
            }
            return;
          }
          const p = buildProxyObj();
          if (!p && !cur.server) return toast('请先填写代理地址', 'warn');
          resBox.textContent = '正在测试代理出口 IP 与 Muse 会话…';
          try {
            const r = await api(`/admin/accounts/${id}/proxy/test`, {
              method: 'POST',
              body: p ? JSON.stringify({ proxy: p }) : undefined,
            });
            resBox.innerHTML = `${r.proxy_reachable ? '✓ 代理可达' : '✗ 代理不可达'}${r.via_front_proxy ? ' <span class="badge">经前置中转</span>' : ''}${r.exit_ip ? ` · 出口 IP: <b>${esc(r.exit_ip)}</b>` : ''}${r.exit_country ? ` <span class="badge ${r.region_match === false ? 'warn' : 'ok'}">${esc(r.exit_country)}</span>` : ''}${r.session_ok !== null && r.session_ok !== undefined ? ` · 会话: ${r.session_ok ? '有效' : '失败'}` : ''}<br>${esc(r.message || '')}`;
            toast(r.ok ? '✓ 代理检测通过' : '代理检测未通过', r.ok ? 'ok' : 'warn');
            if (r.tested_saved_proxy) reloadActiveViews();
          } catch (e) {
            resBox.textContent = '测试出错：' + e.message;
            toast('测试失败：' + e.message, 'bad');
          }
        };
        ov.querySelector('[data-save]').onclick = async () => {
          if (reuseSourceId) {
            try {
              await api('/admin/accounts/batch', {
                method: 'POST',
                body: JSON.stringify({ ids: [id], action: 'assign_shared_proxy', source_account_id: reuseSourceId }),
              });
              toast('✓ 已复用并绑定该独立代理', 'ok');
              closeFn();
              reloadActiveViews();
            } catch (e) {
              toast('保存失败：' + e.message, 'bad');
            }
            return;
          }
          const p = buildProxyObj();
          if (!p) return toast('请输入代理地址（若要清除请点移除代理）', 'warn');
          try {
            await api(`/admin/accounts/${id}`, {
              method: 'PATCH',
              body: JSON.stringify({ proxy: p }),
            });
            toast('✓ 代理配置已保存', 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('保存失败：' + e.message, 'bad');
          }
        };
        ov.querySelector('[data-clear]').onclick = async () => {
          try {
            await api(`/admin/accounts/${id}`, {
              method: 'PATCH',
              body: JSON.stringify({ proxy: null }),
            });
            toast('✓ 已移除代理，恢复默认网络', 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('操作失败：' + e.message, 'bad');
          }
        };
      },
    });
  },

  async openCredentials(id) {
    let cred;
    try {
      cred = await api(`/admin/accounts/${id}/credentials`);
      this.credCache[id] = cred;
    } catch (e) {
      return toast('读取凭证失败：' + e.message, 'bad');
    }

    let totpData = cred.totp || null;
    let timer = null;
    let showPass = false;

    const ltypeLabel = LOGIN_TYPE_LABELS[cred.login_type] || cred.login_type || '待登录';
    openModal({
      title: `登录凭证与接码：${cred.label || id}`,
      wide: true,
      body: `
        <div class="preview-list" style="gap:10px">
          <div class="preview-item">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div>
                <div class="text-muted" style="font-size:11px">登录邮箱</div>
                <div class="mono" style="font-size:14px;font-weight:700">${esc(cred.email || '未填写')}</div>
              </div>
              <div style="display:flex;gap:6px;align-items:center">
                <span class="badge info">${esc(ltypeLabel)}</span>
                ${cred.region_hint ? `<span class="badge warn">${esc(cred.region_hint)}节点</span>` : ''}
                ${cred.email ? `<button class="btn-primary btn-xs" id="credCopyEmail">复制邮箱</button>` : ''}
              </div>
            </div>
          </div>

          ${cred.password ? `
          <div class="preview-item">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div>
                <div class="text-muted" style="font-size:11px">登录密码</div>
                <div class="mono" id="credPassVal" style="font-size:14px;font-weight:700">••••••••••••</div>
              </div>
              <div style="display:flex;gap:6px">
                <button class="btn-ghost btn-xs" id="credTogglePass">显示</button>
                <button class="btn-primary btn-xs" id="credCopyPass">复制密码</button>
              </div>
            </div>
          </div>` : ''}

          ${cred.totp_secret ? `
          <div class="preview-item">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div>
                <div class="text-muted" style="font-size:11px">2FA 动态验证码（本地实时计算）</div>
                <div style="display:flex;align-items:baseline;gap:10px;margin-top:2px">
                  <span class="mono" id="credTotpCode" style="font-size:24px;font-weight:800;letter-spacing:3px;color:var(--primary)">${esc(totpData ? totpData.code : '密钥无效')}</span>
                  <span class="text-muted" id="credTotpLeft" style="font-size:12px">${totpData ? `${totpData.remaining}s 后刷新` : ''}</span>
                </div>
                <div class="mono text-muted" style="font-size:11px;margin-top:4px">密钥：${esc(cred.totp_secret)}</div>
              </div>
              <div style="display:flex;gap:6px;flex-wrap:wrap">
                ${totpData ? `<button class="btn-primary btn-xs" id="credCopyTotp">复制 6 位码</button>` : ''}
                <button class="btn-ghost btn-xs" id="credCopySecret">复制密钥</button>
                ${safeHttpUrl(cred.totp_url) ? `<a class="btn-ghost btn-xs" href="${esc(safeHttpUrl(cred.totp_url))}" target="_blank" rel="noopener noreferrer" style="text-decoration:none;display:inline-flex;align-items:center">备用网址</a>` : ''}
              </div>
            </div>
          </div>` : ''}

          ${cred.verify_url ? `
          <div class="preview-item">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div style="min-width:0;flex:1">
                <div class="text-muted" style="font-size:11px">收验证码 / 接码链接</div>
                <div class="mono" style="font-size:12px;word-break:break-all">${esc(cred.verify_url)}</div>
              </div>
              <div style="display:flex;gap:6px;flex-wrap:wrap">
                <button class="btn-primary btn-xs" id="credFetchOtp">一键收码</button>
                <button class="btn-ghost btn-xs" id="credCopyVerify">复制链接</button>
                ${safeHttpUrl(cred.verify_url) ? `<a class="btn-ghost btn-xs" href="${esc(safeHttpUrl(cred.verify_url))}" target="_blank" rel="noopener noreferrer" style="text-decoration:none;display:inline-flex;align-items:center">浏览器打开 ↗</a>` : ''}
              </div>
            </div>
            <div id="credOtpOut" class="mt-2"></div>
          </div>` : ''}

          ${(cred.login_notes || cred.remark) ? `
          <div class="hint" style="margin:0">
            ${cred.login_notes ? `<div><b>登录要点：</b>${esc(cred.login_notes)}</div>` : ''}
            ${cred.remark ? `<div><b>备注：</b>${esc(cred.remark)}</div>` : ''}
          </div>` : ''}
        </div>`,
      footer: `
        <button class="btn-ghost" data-edit>编辑凭证</button>
        <button class="btn-ghost" data-cancel>关闭</button>
        <button class="btn-primary" data-login>${cred.pending ? '打开 Chrome 去登录' : '重登 / 刷新凭证'}</button>`,
      onMount(ov, closeFn) {
        const stopTimer = () => { if (timer) { clearInterval(timer); timer = null; } };
        const cleanupClose = () => { stopTimer(); closeFn(); };
        ov.querySelector('[data-cancel]').onclick = cleanupClose;
        ov.querySelector('[data-close]').onclick = cleanupClose;
        ov.onclick = (e) => { if (e.target === ov) cleanupClose(); };
        ov.querySelector('[data-edit]').onclick = () => { cleanupClose(); Accounts.editMeta(id); };
        ov.querySelector('[data-login]').onclick = () => { cleanupClose(); Accounts.reloginQuick(id); };

        const copyEmailBtn = ov.querySelector('#credCopyEmail');
        if (copyEmailBtn) copyEmailBtn.onclick = () => Accounts.copyText(cred.email, '邮箱已复制');

        const togglePassBtn = ov.querySelector('#credTogglePass');
        const passValEl = ov.querySelector('#credPassVal');
        if (togglePassBtn && passValEl) {
          togglePassBtn.onclick = () => {
            showPass = !showPass;
            passValEl.textContent = showPass ? cred.password : '••••••••••••';
            togglePassBtn.textContent = showPass ? '隐藏' : '显示';
          };
        }
        const copyPassBtn = ov.querySelector('#credCopyPass');
        if (copyPassBtn) copyPassBtn.onclick = () => Accounts.copyText(cred.password, '密码已复制（30秒后自动清空剪贴板）', true);
        const copySecretBtn = ov.querySelector('#credCopySecret');
        if (copySecretBtn) copySecretBtn.onclick = () => Accounts.copyText(cred.totp_secret, '2FA 密钥已复制（30秒后自动清空剪贴板）', true);
        const copyVerifyBtn = ov.querySelector('#credCopyVerify');
        if (copyVerifyBtn) copyVerifyBtn.onclick = () => Accounts.copyText(cred.verify_url, '接码链接已复制');
        const copyTotpBtn = ov.querySelector('#credCopyTotp');
        if (copyTotpBtn) copyTotpBtn.onclick = () => Accounts.copyText(totpData ? totpData.code : '', '6 位验证码已复制（30秒后自动清空剪贴板）', true);

        const fetchOtpBtn = ov.querySelector('#credFetchOtp');
        const otpOut = ov.querySelector('#credOtpOut');
        if (fetchOtpBtn && otpOut) {
          fetchOtpBtn.onclick = async () => {
            fetchOtpBtn.disabled = true;
            otpOut.innerHTML = '<div class="hint">正在拉取最新验证码…</div>';
            try {
              const r = await api(`/admin/accounts/${id}/fetch-otp`, { method: 'POST' });
              const btns = (r.codes || []).map(c => `<button type="button" class="btn-primary btn-xs mono" onclick="Accounts.copyText(${escJsAttr(c)},${escJsAttr('验证码 ' + c + ' 已复制')})">复制 ${esc(c)}</button>`).join(' ');
              otpOut.innerHTML = `<div class="vault-otp-box"><div>${btns || '<span class="badge warn">未识别出 6 位数字</span>'}</div><div class="mono text-muted" style="font-size:11px;word-break:break-all">${esc(r.preview || '')}</div></div>`;
            } catch (e) {
              otpOut.innerHTML = `<div class="hint" style="color:var(--danger)">拉取失败：${esc(e.message)}</div>`;
            } finally {
              fetchOtpBtn.disabled = false;
            }
          };
        }

        if (cred.totp_secret && totpData) {
          const codeEl = ov.querySelector('#credTotpCode');
          const leftEl = ov.querySelector('#credTotpLeft');
          let fetching = false;
          timer = setInterval(async () => {
            if (!document.body.contains(ov)) return stopTimer();
            totpData.remaining -= 1;
            if (totpData.remaining <= 0 && !fetching) {
              fetching = true;
              try {
                const fresh = await api(`/admin/accounts/${id}/totp`);
                totpData = fresh;
                if (codeEl) codeEl.textContent = fresh.code;
              } catch (e) {
                totpData.remaining = 30;
              } finally {
                fetching = false;
              }
            }
            if (leftEl && totpData) leftEl.textContent = `${Math.max(1, totpData.remaining)}s 后刷新`;
          }, 1000);
        }
      },
    });
  },

  async editMeta(id) {
    const acc = State.accounts.find(a => a.id === id) || {};
    let cred = {};
    try {
      cred = await api(`/admin/accounts/${id}/credentials`);
    } catch (e) {}
    let selectedColor = acc.color || '';
    const curType = cred.login_type || acc.login_type || 'email_otp';
    openModal({
      title: '编辑账号与登录信息',
      wide: true,
      body: `
        <div class="form-row">
          <div class="form-group">
            <label>账号名称</label>
            <input type="text" id="edLabel" value="${esc(acc.label || '')}">
          </div>
          <div class="form-group">
            <label>登录邮箱</label>
            <input type="text" id="edEmail" value="${esc(cred.email || acc.email || '')}" placeholder="user@example.com">
          </div>
        </div>
        <div class="form-row mt-2">
          <div class="form-group">
            <label>登录方式</label>
            <select id="edLoginType">
              <option value="email_otp" ${curType === 'email_otp' ? 'selected' : ''}>邮箱 + 接码链接</option>
              <option value="password_2fa" ${curType === 'password_2fa' ? 'selected' : ''}>邮箱 + 密码 + 2FA</option>
              <option value="password_otp" ${curType === 'password_otp' ? 'selected' : ''}>邮箱 + 密码 + 接码链接</option>
              <option value="password" ${curType === 'password' ? 'selected' : ''}>仅邮箱 + 密码</option>
              <option value="cookie" ${curType === 'cookie' ? 'selected' : ''}>纯 Cookie</option>
            </select>
          </div>
          <div class="form-group">
            <label>建议节点 / 地区</label>
            <input type="text" id="edRegion" value="${esc(cred.region_hint || acc.region_hint || '')}" placeholder="例如：JP / US">
          </div>
        </div>
        <div class="form-group mt-2">
          <label>收验证码 / 接码链接</label>
          <input type="text" id="edVerifyUrl" value="${esc(cred.verify_url || acc.verify_url || '')}" placeholder="https://...">
        </div>
        <div class="form-row mt-2">
          <div class="form-group">
            <label>登录密码</label>
            <input type="text" id="edPassword" value="${esc(cred.password || '')}" placeholder="可选">
          </div>
          <div class="form-group">
            <label>2FA 密钥（Base32）</label>
            <input type="text" id="edTotp" value="${esc(cred.totp_secret || '')}" placeholder="例如 16 位大写字母数字">
          </div>
        </div>
        <div class="form-row mt-2">
          <div class="form-group">
            <label>2FA 取码网址（可选）</label>
            <input type="text" id="edTotpUrl" value="${esc(cred.totp_url || acc.totp_url || '')}" placeholder="https://2fa.live">
          </div>
          <div class="form-group">
            <label>登录要点</label>
            <input type="text" id="edLoginNotes" value="${esc(cred.login_notes || acc.login_notes || '')}" placeholder="例如：选密码登录；遇自拍按提示提交">
          </div>
        </div>
        <div class="form-group mt-2">
          <label>备注说明</label>
          <input type="text" id="edRemark" value="${esc(acc.remark || '')}" placeholder="记录用途、购买批次等">
        </div>
        <div class="form-group mt-2">
          <label>卡片色标</label>
          <div class="color-swatches" id="edSwatches">
            ${ACCOUNT_COLORS.map(c => `<button type="button" class="color-swatch ${c.id === selectedColor ? 'on' : ''}" data-c="${esc(c.id)}" title="${esc(c.label)}" style="background:${c.hex}"></button>`).join('')}
          </div>
        </div>`,
      footer: '<button class="btn-ghost" data-cancel>取消</button><button class="btn-primary" data-ok>保存</button>',
      onMount(ov, closeFn) {
        ov.querySelectorAll('#edSwatches .color-swatch').forEach(btn => {
          btn.onclick = () => {
            selectedColor = btn.dataset.c || '';
            ov.querySelectorAll('#edSwatches .color-swatch').forEach(b => b.classList.toggle('on', b === btn));
          };
        });
        ov.querySelector('[data-cancel]').onclick = closeFn;
        ov.querySelector('[data-ok]').onclick = async () => {
          const label = ov.querySelector('#edLabel').value.trim();
          const email = ov.querySelector('#edEmail').value.trim();
          if (!label && !email) return toast('名称或邮箱不能同时为空', 'warn');
          const body = {
            label: label || email,
            email,
            login_type: ov.querySelector('#edLoginType').value,
            region_hint: ov.querySelector('#edRegion').value.trim(),
            verify_url: ov.querySelector('#edVerifyUrl').value.trim(),
            password: ov.querySelector('#edPassword').value,
            totp_secret: ov.querySelector('#edTotp').value.trim(),
            totp_url: ov.querySelector('#edTotpUrl').value.trim(),
            login_notes: ov.querySelector('#edLoginNotes').value.trim(),
            remark: ov.querySelector('#edRemark').value.trim(),
            color: selectedColor,
          };
          try {
            await api(`/admin/accounts/${id}`, {
              method: 'PATCH',
              body: JSON.stringify(body),
            });
            delete Accounts.credCache[id];
            toast('✓ 已更新', 'ok');
            closeFn();
            reloadActiveViews();
          } catch (e) {
            toast('保存失败：' + e.message, 'bad');
          }
        };
      },
    });
  },

  async toggle(id, enabled) {
    try {
      await api(`/admin/accounts/${id}`, { method: 'PATCH', body: JSON.stringify({ enabled }) });
      toast(enabled ? '已启用' : '已禁用', 'ok');
      this.load();
    } catch (e) {
      toast('操作失败：' + e.message, 'bad');
    }
  },

  updateCookie(id) {
    openModal({
      title: '粘贴更新 Cookie',
      wide: true,
      body: `
        <div class="hint mb-3">粘贴该账号最新的 Cookie（支持请求头 / JSON / Netscape / curl，自动识别）</div>
        <textarea id="cookieInput" class="paste-area" placeholder="hatch_sess=...; hatch_vml=..."></textarea>`,
      footer: '<button class="btn-ghost" data-cancel>取消</button><button class="btn-primary" data-ok>更新</button>',
      onMount(ov, closeFn) {
        ov.querySelector('[data-ok]').onclick = async () => {
          const raw = ov.querySelector('#cookieInput').value.trim();
          if (!raw) return toast('请粘贴 Cookie', 'warn');
          try {
            await api(`/admin/accounts/${id}/cookies`, {
              method: 'POST', body: JSON.stringify({ cookie_header: raw }),
            });
            toast('Cookie 已更新', 'ok');
            closeFn(); Accounts.load();
          } catch (e) { toast('更新失败：' + e.message, 'bad'); }
        };
        ov.querySelector('[data-cancel]').onclick = closeFn;
      },
    });
  },

  async del(id, label) {
    if (!await confirmDialog(`确定删除账号「${label}」？如果窗口已打开将同步关闭。`, { danger: true, title: '删除账号' })) return;
    try {
      await api(`/admin/accounts/${id}`, { method: 'DELETE' });
      notifyDesktopAccountSession('closeAccountSession', id);
      this.selectedIds.delete(id);
      delete this.credCache[id];
      toast('已删除', 'ok');
      reloadActiveViews();
    } catch (e) {
      toast('删除失败：' + e.message, 'bad');
    }
  },
};

document.addEventListener('DOMContentLoaded', () => {
  const filterBar = $('accFilter');
  if (filterBar) {
    filterBar.onclick = (e) => {
      const btn = e.target.closest('button[data-f]');
      if (!btn) return;
      $$('button[data-f]', filterBar).forEach(b => b.classList.toggle('on', b === btn));
      State.filter = btn.dataset.f;
      Accounts.render();
    };
  }

  const viewSeg = $('accViewMode');
  if (viewSeg) {
    viewSeg.onclick = (e) => {
      const btn = e.target.closest('button[data-v]');
      if (!btn) return;
      Accounts.viewMode = btn.dataset.v;
      localStorage.setItem(VIEW_MODE_STORE, Accounts.viewMode);
      Accounts.render();
    };
  }

  const sortSel = $('accSort');
  if (sortSel) {
    sortSel.value = Accounts.sortMode;
    sortSel.onchange = () => {
      Accounts.sortMode = sortSel.value;
      localStorage.setItem(SORT_MODE_STORE, Accounts.sortMode);
      Accounts.render();
    };
  }

  const searchInput = $('accSearch');
  const clearBtn = $('accSearchClear');
  if (searchInput) {
    const onAccSearch = debounce(() => {
      Accounts.searchQuery = searchInput.value;
      Accounts.render();
    }, 120);
    searchInput.oninput = () => {
      if (clearBtn) clearBtn.hidden = !searchInput.value;
      onAccSearch();
    };
  }

  // 按 / 键快速聚焦搜索框，按 L 键切换隐私遮罩
  document.addEventListener('keydown', (e) => {
    if (State.page !== 'accounts') return;
    if (document.querySelector('.modal-overlay')) return;
    const tag = (document.activeElement && document.activeElement.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
    if (e.key === '/' && searchInput) {
      e.preventDefault();
      searchInput.focus();
    } else if ((e.key === 'l' || e.key === 'L') && !e.metaKey && !e.ctrlKey && !e.altKey) {
      e.preventDefault();
      Accounts.togglePrivacyMask();
    }
  });

  // 极速入库条：实时解析、Cmd/Ctrl+Enter 入库、拖拽 .txt/.json 文件直入
  const qaInput = $('quickAddInput');
  const qaDock = $('quickAddDock');
  if (qaInput) {
    qaInput.oninput = () => {
      clearTimeout(Accounts.qaTimer);
      Accounts.qaTimer = setTimeout(() => Accounts.runQuickAddPreview(), 240);
    };
    qaInput.onkeydown = (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') {
        e.preventDefault();
        Accounts.quickAddSubmit();
      }
    };
  }
  if (qaDock && qaInput) {
    qaDock.ondragover = (e) => { e.preventDefault(); qaDock.classList.add('dragover'); };
    qaDock.ondragleave = () => qaDock.classList.remove('dragover');
    qaDock.ondrop = async (e) => {
      e.preventDefault();
      qaDock.classList.remove('dragover');
      const files = Array.from(e.dataTransfer?.files || []);
      if (!files.length) return;
      const chunks = [];
      for (const f of files) {
        try { chunks.push(await f.text()); } catch (err) {}
      }
      if (chunks.length) {
        qaInput.value = chunks.join('\n');
        await Accounts.runQuickAddPreview();
      }
    };
  }

  // 全局快捷粘贴：在账号库页面任意空白处按 Cmd/Ctrl+V 粘贴卡密时自动落入极速入库条
  document.addEventListener('paste', (e) => {
    if (State.page !== 'accounts' || !qaInput) return;
    const tag = (document.activeElement && document.activeElement.tagName) || '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
    if (document.querySelector('.modal-overlay')) return;
    const text = (e.clipboardData && e.clipboardData.getData('text')) || '';
    if (text && text.includes('@') && (text.includes('----') || text.includes('http') || text.includes('密码') || text.includes('2FA') || text.includes('账号'))) {
      e.preventDefault();
      qaInput.value = text.trim();
      qaInput.scrollIntoView({ behavior: 'smooth', block: 'center' });
      Accounts.runQuickAddPreview();
    }
  });
});
});
