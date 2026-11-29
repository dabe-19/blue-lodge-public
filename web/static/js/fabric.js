// ── Fabric & Swarm Console (js/fabric.js) ───────────────────────────────────
// 100% Pure DOM APIs — ZERO innerHTML, outerHTML, alert, confirm, or prompt.
// All mutating API calls automatically receive X-Lodge-Token via session.js.
(function () {
  'use strict';

  const COMPUTE_CLASSES = [
    { id: 'full_compute', label: 'FULL COMPUTE', desc: 'Dedicated local GPU server (e.g. RTX 3060 / laptop GPU)' },
    { id: 'hybrid_edge', label: 'HYBRID EDGE', desc: 'Local small E2B/E4B + remote powerhouse escalation' },
    { id: 'thin_client', label: 'THIN CLIENT', desc: 'Zero-GPU SBC/VM; never starts local llama-server' },
    { id: 'standalone_endpoint', label: 'STANDALONE ENDPOINT', desc: 'Headless shared LAN/Tailscale inference host' },
  ];

  const OBJECTIVES = [
    'interactive', 'quick_chat', 'triage', 'coding', 'remediation',
    'pr_review', 'evaluator', 'advisor', 'vision', 'sdr_summary', 'subagents',
  ];

  const PRESETS = {
    local_managed: {
      kind: 'local_managed', tier: 1, api_format: 'llamacpp',
      url: 'http://127.0.0.1:8080', concurrency_mode: 'exclusive_1slot', max_slots: 1,
      share_with_swarm: true, auth_type: 'none',
    },
    standalone_shared: {
      kind: 'standalone_shared', tier: 2, api_format: 'openai_compat',
      url: 'http://192.168.1.50:8080', concurrency_mode: 'exclusive_1slot', max_slots: 1,
      share_with_swarm: false, auth_type: 'none',
    },
    cloud_api: {
      kind: 'cloud_api', tier: 3, api_format: 'openai_compat',
      url: 'https://openrouter.ai/api/v1', concurrency_mode: 'cloud_concurrent', max_slots: 4,
      share_with_swarm: false, auth_type: 'bearer',
    },
    ssh_worker: {
      kind: 'standalone_shared', tier: 2, api_format: 'llamacpp',
      url: 'http://127.0.0.1:18080', concurrency_mode: 'exclusive_1slot', max_slots: 1,
      share_with_swarm: false, auth_type: 'none',
    },
  };

  let activeTab = 'topology';
  let state = {
    registry: null,
    swarm: null,
    swarmCa: null,
    leases: null,
    secretRefs: [],
    dialogueConfig: null,
    dialogueTemplates: {},
    dialogueThreads: [],
    curiosity: null,
    proposals: null,
    offload: null,
    showCuriosityTraces: false,
    showPacingMenu: false,
    showProposalGuardrails: false,
    showOffloadSettings: false,
    expandedThreadId: null,
    expandedTurns: [],
    showDialogueConfig: false,
    lastInvite: null,
    copiedInvite: false,
    editingId: null,
    wizardPreset: 'standalone_shared',
    notice: null,
    pendingConfirmKey: null,
    confirmTimer: null,
    // Persistent UI layout & draft inputs so refreshes NEVER lose user work
    swarmSubTab: null, // 'invite' | 'join' | 'settings' (auto-picks on first load)
    showIdentitySettings: false,
    showInvAdvanced: false,
    showJoinManual: false,
    showCaDetails: false,
    drafts: {},
  };

  function isUserInteracting() {
    const mount = document.getElementById('fabricConsole');
    if (!mount) return false;
    const ae = document.activeElement;
    if (!ae || !mount.contains(ae)) return false;
    return ae.tagName === 'INPUT' || ae.tagName === 'TEXTAREA' || ae.tagName === 'SELECT';
  }

  function bindDraft(inputEl, key, defaultVal) {
    if (key in state.drafts) {
      if (inputEl.type === 'checkbox') inputEl.checked = !!state.drafts[key];
      else inputEl.value = state.drafts[key];
    } else if (defaultVal !== undefined) {
      if (inputEl.type === 'checkbox') inputEl.checked = !!defaultVal;
      else inputEl.value = String(defaultVal);
    }
    const ev = (inputEl.tagName === 'SELECT' || inputEl.type === 'checkbox') ? 'change' : 'input';
    inputEl.addEventListener(ev, () => {
      state.drafts[key] = inputEl.type === 'checkbox' ? inputEl.checked : inputEl.value;
    });
    return inputEl;
  }

  async function copyToClipboard(text) {
    if (navigator.clipboard && window.isSecureContext) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (e) { /* fall through to execCommand fallback for HTTP LAN origins */ }
    }
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.position = 'fixed';
      ta.style.left = '-9999px';
      document.body.appendChild(ta);
      ta.select();
      ta.setSelectionRange(0, text.length);
      const ok = document.execCommand('copy');
      document.body.removeChild(ta);
      return !!ok;
    } catch (e) {
      return false;
    }
  }

  function textArea(id, value, placeholder) {
    const t = document.createElement('textarea');
    if (id) t.id = id;
    t.className = 'fab-textarea';
    t.value = value == null ? '' : String(value);
    if (placeholder) t.placeholder = placeholder;
    return t;
  }

  // ── Pure DOM helpers ──────────────────────────────────────────────────────

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined && text !== null) n.textContent = String(text);
    return n;
  }

  function clear(node) {
    while (node && node.firstChild) node.removeChild(node.firstChild);
  }

  function btn(label, cls, onClick, title) {
    const b = el('button', 'tactile-btn ' + (cls || ''), label);
    b.type = 'button';
    if (title) b.title = title;
    if (onClick) b.addEventListener('click', onClick);
    return b;
  }

  function chip(text, kind) {
    return el('span', 'fab-chip' + (kind ? ' fab-chip-' + kind : ''), text);
  }

  function field(labelText, inputEl, hintText) {
    const wrap = el('label', 'fab-field');
    wrap.appendChild(el('span', 'fab-field-label', labelText));
    wrap.appendChild(inputEl);
    if (hintText) wrap.appendChild(el('span', 'fab-field-hint', hintText));
    return wrap;
  }

  function textInput(id, value, placeholder, type) {
    const i = document.createElement('input');
    i.type = type || 'text';
    if (id) i.id = id;
    i.className = 'fab-input';
    i.value = value == null ? '' : String(value);
    if (placeholder) i.placeholder = placeholder;
    return i;
  }

  function selectInput(id, options, value) {
    const s = document.createElement('select');
    if (id) s.id = id;
    s.className = 'fab-input';
    options.forEach((opt) => {
      const o = document.createElement('option');
      if (typeof opt === 'string') {
        o.value = opt;
        o.textContent = opt;
      } else {
        o.value = opt.value;
        o.textContent = opt.label;
      }
      if (o.value === String(value ?? '')) o.selected = true;
      s.appendChild(o);
    });
    return s;
  }

  function setNotice(kind, text) {
    state.notice = { kind, text, ts: Date.now() };
    render();
  }

  function twoClickConfirm(key, label, armedLabel, cls, action) {
    const isArmed = state.pendingConfirmKey === key;
    return btn(isArmed ? armedLabel : label, (cls || '') + (isArmed ? ' fab-btn-danger-armed' : ''), () => {
      if (state.pendingConfirmKey === key) {
        state.pendingConfirmKey = null;
        if (state.confirmTimer) clearTimeout(state.confirmTimer);
        action();
      } else {
        state.pendingConfirmKey = key;
        if (state.confirmTimer) clearTimeout(state.confirmTimer);
        state.confirmTimer = setTimeout(() => {
          state.pendingConfirmKey = null;
          render();
        }, 4000);
        render();
      }
    });
  }

  function fmtSec(sec) {
    const s = Math.max(0, parseInt(sec || 0, 10));
    if (s >= 3600) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
    if (s >= 60) return `${Math.floor(s / 60)}m ${s % 60}s`;
    return `${s}s`;
  }

  // ── API Client ────────────────────────────────────────────────────────────

  async function apiGet(path) {
    const r = await fetch(path, { cache: 'no-store' });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.message || data.error || `HTTP ${r.status}`);
    return data;
  }

  async function apiPost(path, body) {
    const r = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {}),
      cache: 'no-store',
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.message || data.error || `HTTP ${r.status}`);
    return data;
  }

  async function apiDelete(path) {
    const r = await fetch(path, { method: 'DELETE', cache: 'no-store' });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.message || data.error || `HTTP ${r.status}`);
    return data;
  }

  function epList(reg) {
    const raw = (reg && reg.endpoints) || {};
    return Array.isArray(raw) ? raw : Object.values(raw);
  }

  async function refreshAll(silent) {
    // Never interrupt active typing/selection inside forms during background poll ticks!
    if (silent && (isUserInteracting() || activeTab === 'wizard')) {
      return;
    }
    try {
      const [reg, sw, ca, ls, refs, dlgCfg, dlgThr, curSt, propSt, offSt] = await Promise.all([
        apiGet('/api/endpoints/registry').catch(() => null),
        apiGet('/api/swarm/fabric').catch(() => null),
        apiGet('/api/swarm/ca/status').catch(() => null),
        apiGet('/api/ipc/leases').catch(() => null),
        apiGet('/api/endpoints/secret-refs').catch(() => ({ secret_refs: [] })),
        apiGet('/api/swarm/dialogue/config').catch(() => null),
        apiGet('/api/swarm/dialogue/threads').catch(() => null),
        apiGet('/api/swarm/curiosity').catch(() => null),
        apiGet('/api/swarm/proposals').catch(() => null),
        apiGet('/api/swarm/offload').catch(() => null),
      ]);
      if (reg) state.registry = reg;
      if (sw) state.swarm = sw;
      if (ca) state.swarmCa = ca;
      if (ls) state.leases = ls;
      if (refs) state.secretRefs = refs.secret_refs || refs.refs || [];
      if (dlgCfg && dlgCfg.config) {
        state.dialogueConfig = dlgCfg.config;
        if (dlgCfg.templates) state.dialogueTemplates = dlgCfg.templates;
      }
      if (dlgThr && Array.isArray(dlgThr.threads)) {
        state.dialogueThreads = dlgThr.threads;
      }
      if (curSt && curSt.ok) {
        state.curiosity = curSt;
      }
      if (propSt && propSt.ok) {
        state.proposals = propSt;
      }
      if (offSt && offSt.ok) {
        state.offload = offSt;
      }
      if (state.expandedThreadId && activeTab === 'dialogue') {
        const det = await apiGet(`/api/swarm/dialogue/threads/${encodeURIComponent(state.expandedThreadId)}`).catch(() => null);
        if (det && Array.isArray(det.turns)) state.expandedTurns = det.turns;
      }
      // Re-check before wiping/rebuilding DOM in case user started typing while fetch was in flight
      if (silent && (isUserInteracting() || activeTab === 'wizard')) {
        return;
      }
      render();
    } catch (e) {
      if (!silent) setNotice('err', `Refresh failed: ${e.message}`);
    }
  }

  // ── Tab 1: Topology, Swarm & Tier B Recruit Queue ─────────────────────────

  function renderTopologyTab(root) {
    const reg = state.registry || {};
    const np = reg.node_profile || { node_id: 'lodge-node', compute_class: 'full_compute' };
    const sw = state.swarm || { state: { role: 'solo', recruit_policy: 'ask_operator' }, peers: [], recruits: { pending: [], cooldowns: [] } };
    const st = sw.state || {};
    const recruits = sw.recruits || { pending: [], cooldowns: [] };
    const rings = sw.rings || { own_ring: st.own_ring || {}, memberships: st.memberships || [], memberships_max: 8 };
    const ownRing = rings.own_ring || {};
    const mems = rings.memberships || [];
    const ranks = sw.ranks || [];
    const ca = state.swarmCa || {};
    const caHints = ca.advertise_hints || {};

    // Pick sensible default pairing tab once state loads: Host -> 'invite', Solo -> 'join'
    if (!state.swarmSubTab && state.swarm) {
      state.swarmSubTab = (st.role && st.role !== 'solo') ? 'invite' : 'join';
    }
    const curSub = state.swarmSubTab || 'invite';

    // 1. Compact Node Identity & Settings Strip (expandable only when operator wants to edit class/trust)
    const idCard = el('div', 'fab-card');
    const cHead = el('div', 'fab-card-head');
    cHead.appendChild(el('div', 'fab-card-title', `THIS NODE · ${np.node_id || st.node_id || 'node'}`));
    const cBadges = el('div', 'fab-row');
    cBadges.appendChild(chip((np.compute_class || 'full_compute').toUpperCase(), 'accent'));
    cBadges.appendChild(chip(st.role === 'coordinator' ? 'RING MASTER' : (st.role || 'solo').toUpperCase(),
      st.role === 'solo' ? 'muted' : st.role === 'standby' ? 'warn' : 'ok'));
    if (ownRing.self_addr) cBadges.appendChild(chip(ownRing.self_addr, 'accent'));
    if (ca.initialized) cBadges.appendChild(chip('CA ACTIVE', 'ok'));
    cBadges.appendChild(chip(`TRUST: ${(st.peer_tool_trust || 'full_trust').toUpperCase()}`, 'ok'));
    cBadges.appendChild(btn(state.showIdentitySettings ? 'HIDE SETTINGS ▴' : '⚙ NODE & TRUST SETTINGS ▾', 'fab-btn-sm', () => {
      state.showIdentitySettings = !state.showIdentitySettings;
      render();
    }));
    cHead.appendChild(cBadges);
    idCard.appendChild(cHead);

    if (state.showIdentitySettings) {
      idCard.appendChild(el('div', 'fab-subhead', 'COMPUTE CLASS'));
      const classGrid = el('div', 'fab-class-grid');
      COMPUTE_CLASSES.forEach((cc) => {
        const active = (np.compute_class || 'full_compute') === cc.id;
        const item = el('button', 'fab-class-pill' + (active ? ' active' : ''));
        item.type = 'button';
        item.appendChild(el('div', 'fab-class-name', cc.label));
        item.appendChild(el('div', 'fab-class-desc', cc.desc));
        item.addEventListener('click', async () => {
          try {
            const r = await apiPost('/api/endpoints/node-profile', { compute_class: cc.id });
            if (r.registry) state.registry = r.registry;
            setNotice('ok', `Compute class updated to ${cc.id}`);
          } catch (e) { setNotice('err', e.message); }
        });
        classGrid.appendChild(item);
      });
      idCard.appendChild(classGrid);

      idCard.appendChild(el('div', 'fab-subhead', 'PEER NODE TOOL TRUST POLICY (DISCORD + MQTT)'));
      const curTrust = st.peer_tool_trust || 'full_trust';
      const tGrid = el('div', 'fab-class-grid');
      [
        ['full_trust', 'AUTO-TRUST ALL TOOLS', 'Default: Verified peer nodes keep full ops + crypto tools across all follow-up turns'],
        ['ops_only', 'OPS ONLY (NO CRYPTO)', 'Peer nodes get shell/file/git/subagent ops tools, never crypto/trading'],
        ['reputation_gated', 'REPUTATION GATED', 'Strict: Subject peer nodes to Judgment Ledger reputation tiers & Tyler Gate'],
      ].forEach(([pid, plabel, pdesc]) => {
        const b = el('button', 'fab-class-pill' + (curTrust === pid ? ' active' : ''));
        b.type = 'button';
        b.appendChild(el('div', 'fab-class-name', plabel));
        b.appendChild(el('div', 'fab-class-desc', pdesc));
        b.addEventListener('click', async () => {
          try {
            await apiPost('/api/swarm/peer-trust', { policy: pid });
            await refreshAll(false);
            setNotice('ok', `Peer tool trust set to '${pid}'`);
          } catch (e) { setNotice('err', e.message); }
        });
        tGrid.appendChild(b);
      });
      idCard.appendChild(tGrid);
    }
    root.appendChild(idCard);

    // 2. Primary Guided Workflow Card: CONNECT NODES (ONLY ONE SUB-PANEL VISIBLE AT A TIME!)
    const swCard = el('div', 'fab-card');
    const sHead = el('div', 'fab-card-head');
    sHead.appendChild(el('div', 'fab-card-title', 'SWARM PAIRING & RING CONTROLS'));
    sHead.appendChild(el('div', 'fab-muted',
      ownRing.ring_id
        ? `Own Ring: ${ownRing.slug || st.cluster_id} (${ownRing.ring_id}) · Broker: ${ownRing.broker_url || st.broker || 'unset'}`
        : 'Solo Mode — Host a ring or paste an invite token to join one'));
    swCard.appendChild(sHead);

    const subTabs = el('div', 'fab-subtabs');
    [
      ['invite', '① INVITE A PEER (THIS NODE = HOST)'],
      ['join', '② JOIN WITH TOKEN (CONNECT TO A HOST)'],
      ['settings', '③ RING SETTINGS & RECRUIT'],
    ].forEach(([sid, slabel]) => {
      const b = el('button', 'fab-subtab' + (curSub === sid ? ' active' : ''), slabel);
      b.type = 'button';
      b.addEventListener('click', () => {
        state.swarmSubTab = sid;
        render();
      });
      subTabs.appendChild(b);
    });
    swCard.appendChild(subTabs);

    // ── Sub-Tab 1: INVITE A PEER (3 simple fields + 1 unmistakable primary button) ──
    if (curSub === 'invite') {
      const steps = el('div', 'fab-steps');
      const s1 = el('div', 'fab-step'); s1.appendChild(el('strong', '', 'Step 1 · ')); s1.appendChild(document.createTextNode('Enter the peer node name (e.g. hiram) and choose LAN or Tailscale.'));
      const s2 = el('div', 'fab-step'); s2.appendChild(el('strong', '', 'Step 2 · ')); s2.appendChild(document.createTextNode('Click GENERATE INVITE TOKEN below, then click COPY.'));
      const s3 = el('div', 'fab-step'); s3.appendChild(el('strong', '', 'Step 3 · ')); s3.appendChild(document.createTextNode('On the peer node, open ② JOIN WITH TOKEN, paste, and click ENROLL & CONNECT.'));
      steps.appendChild(s1); steps.appendChild(s2); steps.appendChild(s3);
      swCard.appendChild(steps);

      if (!st.role || st.role === 'solo') {
        swCard.appendChild(el('div', 'fab-muted', 'This node is currently in Solo Mode. Open ③ RING SETTINGS to host your own ring first, or use ② JOIN WITH TOKEN to join an existing host.'));
      } else {
        const candList = caHints.candidates || [];
        const candOpts = candList.map((c, idx) => ({ value: String(idx), label: c.label }));
        candOpts.push({ value: 'custom', label: 'Custom URLs (edit in Advanced)' });

        const iForNode = bindDraft(textInput('fabInvForNode', '', 'hiram'), 'invForNode', '');
        const iNetSel = bindDraft(selectInput('fabInvNet', candOpts, candList.length ? '0' : 'custom'), 'invNet', candList.length ? '0' : 'custom');
        const iTtl = bindDraft(selectInput('fabInvTtl', [
          { value: '600', label: '10 minutes (recommended)' },
          { value: '1800', label: '30 minutes' },
          { value: '3600', label: '1 hour' },
        ], '600'), 'invTtl', '600');

        const selIdx = parseInt(iNetSel.value, 10);
        const defBroker = (!Number.isNaN(selIdx) && candList[selIdx] ? candList[selIdx].broker_url : null) || caHints.suggested_broker_url || ownRing.broker_url || st.broker || '';
        const defEnroll = (!Number.isNaN(selIdx) && candList[selIdx] ? candList[selIdx].enroll_url : null) || caHints.suggested_enroll_url || '';

        const iBroker = bindDraft(textInput('fabInvBroker', defBroker, 'tls://<LAN_IP>:8883'), 'invBroker', defBroker);
        const iEnroll = bindDraft(textInput('fabInvEnroll', defEnroll, 'http://<LAN_IP>:3000/api/swarm/enroll'), 'invEnroll', defEnroll);
        const chkWithEnroll = bindDraft(document.createElement('input'), 'invWithEnroll', !!ca.initialized);
        chkWithEnroll.type = 'checkbox';
        if (!('invWithEnroll' in state.drafts)) chkWithEnroll.checked = !!ca.initialized;

        iNetSel.addEventListener('change', () => {
          const idx = parseInt(iNetSel.value, 10);
          if (!Number.isNaN(idx) && candList[idx]) {
            iBroker.value = candList[idx].broker_url || '';
            iEnroll.value = candList[idx].enroll_url || '';
            state.drafts.invBroker = iBroker.value;
            state.drafts.invEnroll = iEnroll.value;
          }
        });

        const grid = el('div', 'fab-form-grid');
        grid.appendChild(field('Peer Node Name (optional)', iForNode, 'Binds this one-time token to e.g. hiram'));
        grid.appendChild(field('Network Path', iNetSel, 'Auto-fills Broker + CSR Enroll URLs'));
        grid.appendChild(field('Token Valid For', iTtl));
        swCard.appendChild(grid);

        const advBtn = el('button', 'fab-disclosure-btn',
          (state.showInvAdvanced ? '▾ ' : '▸ ') + `Advanced URLs & mTLS (${iBroker.value || 'auto'})`);
        advBtn.type = 'button';
        advBtn.addEventListener('click', () => { state.showInvAdvanced = !state.showInvAdvanced; render(); });
        swCard.appendChild(advBtn);

        if (state.showInvAdvanced) {
          const advGrid = el('div', 'fab-form-grid');
          advGrid.appendChild(field('Advertise Broker URL', iBroker));
          advGrid.appendChild(field('CSR Enroll Endpoint URL', iEnroll));
          swCard.appendChild(advGrid);
          const chkRow = el('label', 'fab-check');
          chkRow.appendChild(chkWithEnroll);
          chkRow.appendChild(el('span', '', 'Embed single-use CSR mTLS enrollment token (peer private key never leaves peer)'));
          swCard.appendChild(chkRow);
        }

        swCard.appendChild(btn('GENERATE INVITE TOKEN', 'fab-btn-primary', async () => {
          try {
            const useEnroll = ('invWithEnroll' in state.drafts) ? !!state.drafts.invWithEnroll : !!ca.initialized;
            const res = await apiPost('/api/swarm/invite', {
              ttl: parseInt(iTtl.value, 10) || 600,
              broker: iBroker.value.trim() || undefined,
              for_node: iForNode.value.trim() || undefined,
              enroll_url: useEnroll ? (iEnroll.value.trim() || undefined) : undefined,
              with_enroll: useEnroll,
            });
            state.lastInvite = res;
            state.copiedInvite = false;
            setNotice('ok', `Invite token ready for ${res.for_node || 'any peer'} — copy and paste it into the peer's ② JOIN WITH TOKEN tab.`);
          } catch (e) { setNotice('err', e.message); }
        }));

        if (state.lastInvite && state.lastInvite.invite_token) {
          const tokStr = state.lastInvite.invite_token;
          const tokTail = tokStr.slice(-8);
          const tokBox = el('div', 'fab-token-ready');
          const tHead = el('div', 'fab-card-head');
          const pinNote = state.lastInvite.ca_sha256_pin ? 'mTLS CSR pinned' : 'PSK';
          const whoNote = state.lastInvite.for_node ? `for '${state.lastInvite.for_node}'` : 'any peer';
          tHead.appendChild(el('div', 'fab-card-title', `TOKEN READY #${tokTail} (${whoNote} · ${pinNote} · ring ${state.lastInvite.ring_id || state.lastInvite.cluster_id})`));
          tHead.appendChild(chip('SINGLE-USE', 'ok'));
          tokBox.appendChild(tHead);
          const tokTa = textArea('fabMintedTokenBox', tokStr, '');
          tokTa.readOnly = true;
          tokTa.addEventListener('click', () => { tokTa.select(); });
          tokBox.appendChild(tokTa);
          const tBtns = el('div', 'fab-toolbar');
          tBtns.appendChild(btn(state.copiedInvite ? '✓ COPIED TO CLIPBOARD' : 'COPY INVITE TOKEN', 'fab-btn-primary', async () => {
            const ok = await copyToClipboard(tokStr);
            state.copiedInvite = ok;
            if (ok) {
              setNotice('ok', `Copied token #${tokTail}! Now paste into the peer node → Fabric Console → ② JOIN WITH TOKEN.`);
            } else {
              tokTa.focus();
              tokTa.select();
              setNotice('err', 'Browser blocked auto-copy on HTTP — token is selected above; press Ctrl+C to copy.');
            }
          }));
          tBtns.appendChild(btn('CLEAR', 'fab-btn-sm', () => {
            state.lastInvite = null;
            state.copiedInvite = false;
            render();
          }));
          tokBox.appendChild(tBtns);
          swCard.appendChild(tokBox);
        }
      }
    }

    // ── Sub-Tab 2: JOIN WITH TOKEN (1 paste box + 1 primary button) ──
    if (curSub === 'join') {
      const steps = el('div', 'fab-steps');
      const s1 = el('div', 'fab-step'); s1.appendChild(el('strong', '', 'Step 1 · ')); s1.appendChild(document.createTextNode('Copy a lodge-swarm-v1:... invite token from the Host node (Tab ① INVITE A PEER).'));
      const s2 = el('div', 'fab-step'); s2.appendChild(el('strong', '', 'Step 2 · ')); s2.appendChild(document.createTextNode('Paste it below and click ENROLL & CONNECT. This node generates its own 0600 private key locally and enrolls automatically.'));
      steps.appendChild(s1); steps.appendChild(s2);
      swCard.appendChild(steps);

      const jInv = bindDraft(textArea('fabJoinInvite', '', 'Paste lodge-swarm-v1:... invite token here'), 'joinInvite', '');
      swCard.appendChild(field('Invite Token from Host Node', jInv));

      const chkForeign = document.createElement('input');
      chkForeign.type = 'checkbox';
      bindDraft(chkForeign, 'joinForeign', st.role === 'coordinator');
      const chkAutoStart = document.createElement('input');
      chkAutoStart.type = 'checkbox';
      bindDraft(chkAutoStart, 'joinAutoStart', true);

      const jOpts = el('div', 'fab-toolbar');
      const o1 = el('label', 'fab-check'); o1.appendChild(chkForeign); o1.appendChild(el('span', '', 'Keep my own ring active too (Symmetric Dual-Ring)'));
      const o2 = el('label', 'fab-check'); o2.appendChild(chkAutoStart); o2.appendChild(el('span', '', 'Auto-start / restart Swarm Daemon after enrolling'));
      jOpts.appendChild(o1); jOpts.appendChild(o2);
      swCard.appendChild(jOpts);

      const manBtn = el('button', 'fab-disclosure-btn', (state.showJoinManual ? '▾ ' : '▸ ') + 'Manual Join (without an invite token)');
      manBtn.type = 'button';
      manBtn.addEventListener('click', () => { state.showJoinManual = !state.showJoinManual; render(); });
      swCard.appendChild(manBtn);

      const jCluster = bindDraft(textInput('fabJoinCluster', '', 'blue-lodge'), 'joinCluster', '');
      const jBroker = bindDraft(textInput('fabJoinBroker', '', 'tls://host:8883'), 'joinBroker', '');
      const jPsk = bindDraft(textInput('fabJoinPsk', '', 'Cluster PSK (stored 0600 in keys.conf)', 'password'), 'joinPsk', '');
      if (state.showJoinManual) {
        const mGrid = el('div', 'fab-form-grid');
        mGrid.appendChild(field('Cluster / Ring Slug', jCluster));
        mGrid.appendChild(field('Broker URL (host:port)', jBroker));
        mGrid.appendChild(field('Cluster PSK', jPsk));
        swCard.appendChild(mGrid);
      }

      swCard.appendChild(btn('ENROLL & CONNECT', 'fab-btn-primary', async () => {
        try {
          setNotice('ok', 'Enrolling node (generating local ECDSA key & submitting CSR)...');
          const res = await apiPost('/api/swarm/join', {
            invite: jInv.value.trim() || undefined,
            cluster_id: jCluster.value.trim() || undefined,
            broker: jBroker.value.trim() || undefined,
            psk: jPsk.value.trim() || undefined,
            foreign: chkForeign.checked,
            auto_start_daemon: chkAutoStart.checked,
          });
          state.drafts.joinInvite = '';
          state.drafts.joinPsk = '';
          await refreshAll(false);
          const dPid = res.daemon && res.daemon.pid ? ` · Swarm Daemon PID ${res.daemon.pid}` : '';
          setNotice('ok', `Connected & enrolled into ring cleanly${dPid}`);
        } catch (e) { setNotice('err', e.message); }
      }));
    }

    // ── Sub-Tab 3: RING SETTINGS, STANDBY, LEAVE & OUTBOUND RECRUIT ──
    if (curSub === 'settings') {
      swCard.appendChild(el('div', 'fab-subhead', 'HOST OR RECONFIGURE OWN MASTER RING'));
      const hCluster = bindDraft(textInput('fabHostCluster', st.cluster_id || 'blue-lodge', 'blue-lodge'), 'hostCluster', st.cluster_id || 'blue-lodge');
      const hBroker = bindDraft(textInput('fabHostBroker', st.broker || caHints.suggested_broker_url || '127.0.0.1:1883', 'tls://<LAN_IP>:8883'), 'hostBroker', st.broker || caHints.suggested_broker_url || '127.0.0.1:1883');
      const hTrans = selectInput('fabHostTransport', ['hybrid', 'lan', 'tailscale', 'wan', 'radio'], st.transport || 'hybrid');
      const hTls = selectInput('fabHostTls', ['none', 'tls', 'mtls'], st.tls_mode || 'mtls');
      const hPol = selectInput('fabHostPolicy', ['ask_operator', 'auto_accept_psk', 'deny_all'], st.recruit_policy || 'ask_operator');
      const hCa = textInput('fabHostCa', (st.tls && st.tls.ca_file) || '', '/path/to/ca.crt');
      const hCert = textInput('fabHostCert', (st.tls && st.tls.cert_file) || '', '/path/to/client.crt');
      const hKey = textInput('fabHostKey', (st.tls && st.tls.key_file) || '', '/path/to/client.key');
      const hGrid = el('div', 'fab-form-grid');
      hGrid.appendChild(field('Ring Slug / Cluster ID', hCluster));
      hGrid.appendChild(field('MQTT Broker URL', hBroker));
      hGrid.appendChild(field('Transport', hTrans));
      hGrid.appendChild(field('TLS / mTLS Mode', hTls));
      hGrid.appendChild(field('Recruit Policy', hPol));
      hGrid.appendChild(field('CA Cert Path', hCa));
      hGrid.appendChild(field('Client Cert Path', hCert));
      hGrid.appendChild(field('Client Key Path', hKey));
      swCard.appendChild(hGrid);

      const sActs = el('div', 'fab-toolbar');
      sActs.appendChild(btn('SAVE & ACTIVATE RING MASTER', 'fab-btn-sm fab-btn-ok', async () => {
        try {
          await apiPost('/api/swarm/host', {
            cluster_id: hCluster.value.trim(),
            broker: hBroker.value.trim(),
            transport: hTrans.value,
            tls_mode: hTls.value,
            recruit_policy: hPol.value,
            ca_file: hCa.value.trim(),
            cert_file: hCert.value.trim(),
            key_file: hKey.value.trim(),
          });
          await refreshAll(false);
          setNotice('ok', `Updated own master ring '${hCluster.value.trim()}'`);
        } catch (e) { setNotice('err', e.message); }
      }));
      if (st.role && st.role !== 'solo') {
        if (st.role === 'standby') {
          sActs.appendChild(btn('RESUME SWARM', 'fab-btn-sm fab-btn-ok', async () => {
            try { await apiPost('/api/swarm/resume', {}); await refreshAll(false); setNotice('ok', 'Resumed swarm participation'); }
            catch (e) { setNotice('err', e.message); }
          }));
        } else {
          sActs.appendChild(btn('STANDBY', 'fab-btn-sm', async () => {
            try { await apiPost('/api/swarm/standby', { reason: 'operator' }); await refreshAll(false); setNotice('ok', 'Placed in Swarm Standby'); }
            catch (e) { setNotice('err', e.message); }
          }));
        }
        sActs.appendChild(twoClickConfirm('leave-swarm', 'LEAVE SWARM', 'CONFIRM LEAVE?', 'fab-btn-sm fab-btn-danger', async () => {
          try {
            await apiPost('/api/swarm/leave', {});
            state.lastInvite = null;
            await refreshAll(false);
            setNotice('ok', 'Cleanly left swarm and evicted ephemeral peer endpoints');
          } catch (e) { setNotice('err', e.message); }
        }));
      }
      swCard.appendChild(sActs);

      swCard.appendChild(el('div', 'fab-subhead', 'SEND OUTBOUND RECRUIT (MQTT)'));
      const rNode = bindDraft(textInput('fabRecruitNode', '', 'hiram'), 'recNode', '');
      const rTimeout = bindDraft(textInput('fabRecruitTimeout', '120', '120', 'number'), 'recTimeout', '120');
      const rReason = bindDraft(textInput('fabRecruitReason', '', 'Need 27B coding/advisor capacity'), 'recReason', '');
      const rGrid = el('div', 'fab-form-grid');
      rGrid.appendChild(field('Peer Node ID', rNode));
      rGrid.appendChild(field('Accept Timeout (sec)', rTimeout));
      rGrid.appendChild(field('Reason', rReason));
      swCard.appendChild(rGrid);
      swCard.appendChild(btn('SEND OUTBOUND RECRUIT', 'fab-btn-sm', async () => {
        try {
          const res = await apiPost('/api/swarm/recruit', {
            mode: 'send',
            target_node: rNode.value.trim(),
            cluster_id: st.cluster_id || 'blue-lodge',
            broker: st.broker || '127.0.0.1:1883',
            timeout_sec: parseInt(rTimeout.value, 10) || 120,
            reason: rReason.value.trim(),
          });
          await refreshAll(false);
          setNotice(res.ok ? 'ok' : 'err', res.ok ? `Dispatched signed MQTT recruit to '${rNode.value.trim()}'` : 'Failed to publish recruit');
        } catch (e) { setNotice('err', e.message); }
      }));
    }
    root.appendChild(swCard);

    // 3. Dual-Ring Topology & Blended Ranks
    const ringCard = el('div', 'fab-card');
    const rgHead = el('div', 'fab-card-head');
    rgHead.appendChild(el('div', 'fab-card-title', `DUAL-RING TOPOLOGY & RANKS (${ranks.length} IN OWN RING · ${mems.length}/${rings.memberships_max || 8} FOREIGN)`));
    const rgBadges = el('div', 'fab-row');
    if (ownRing.ring_id) {
      rgBadges.appendChild(chip(`OWN: ${ownRing.ring_id}`, 'ok'));
      if (ownRing.self_addr) rgBadges.appendChild(chip(ownRing.self_addr, 'accent'));
    } else {
      rgBadges.appendChild(chip('OWN RING UNCONFIGURED', 'muted'));
    }
    if (ranks.length > 1 || mems.length > 0) {
      rgBadges.appendChild(twoClickConfirm('sync-fleet-all', '⟳ SYNC FLEET', 'CONFIRM SYNC ALL?', 'fab-btn-sm fab-btn-ok', async () => {
        try {
          setNotice('ok', 'Dispatching signed mTLS code_sync (origin/develop) to all online peers...');
          const res = await apiPost('/api/swarm/sync-fleet', { peer: 'all', remote: 'origin', branch: 'develop', restart_daemon: true });
          await refreshAll(false);
          const lines = (res.results || []).map((r) => r.ok
            ? `${r.executor || r.peer}: ${r.old_sha || '?'}→${r.new_sha || '?'}${r.restarting ? ' (restarting)' : ''}`
            : `${r.peer || '?'}: ${r.error || 'failed'}`);
          setNotice(res.ok ? 'ok' : 'err', `Fleet sync (${res.synced_count || 0} ok / ${res.failed_count || 0} fail): ${lines.join(' · ')}`);
        } catch (e) { setNotice('err', e.message); }
      }));
    }
    rgHead.appendChild(rgBadges);
    ringCard.appendChild(rgHead);

    if (ranks.length) {
      const rTbl = el('table', 'fab-table');
      const rHead = el('thead');
      const rhr = el('tr');
      ['Rank', 'Node', 'Tier', 'Score', 'Eff RTT', '8B Address', '2B QoS', 'Action'].forEach((h) => rhr.appendChild(el('th', '', h)));
      rHead.appendChild(rhr);
      rTbl.appendChild(rHead);
      const rBody = el('tbody');
      const selfNodeId = (np.node_id || st.node_id || '').toLowerCase();
      ranks.forEach((rk) => {
        const tr = el('tr');
        tr.appendChild(el('td', 'fab-mono', `#${rk.rank}`));
        tr.appendChild(el('td', 'fab-mono', rk.node_id + (rk.pinned ? ' ★' : '')));
        tr.appendChild(el('td', '', (rk.role === 'master' ? 'MASTER' : (rk.compute_class || '—')).toUpperCase()));
        tr.appendChild(el('td', 'fab-mono', rk.composite_score == null ? '∞' : String(rk.composite_score)));
        tr.appendChild(el('td', 'fab-mono', `${rk.effective_rtt_ms ?? 0} ms`));
        tr.appendChild(el('td', 'fab-mono', rk.addr || '—'));
        tr.appendChild(el('td', 'fab-mono', rk.qos_tag || '—'));
        const actTd = el('td', 'fab-row');
        if ((rk.node_id || '').toLowerCase() !== selfNodeId) {
          actTd.appendChild(btn('⟳ SYNC', 'fab-btn-sm', async () => {
            try {
              setNotice('ok', `Syncing ${rk.node_id} (origin/develop)...`);
              const res = await apiPost('/api/swarm/sync-fleet', { peer: rk.node_id, remote: 'origin', branch: 'develop', restart_daemon: true });
              await refreshAll(false);
              const r0 = (res.results && res.results[0]) || res;
              setNotice(r0.ok ? 'ok' : 'err', r0.ok
                ? `Synced ${r0.executor || rk.node_id}: ${r0.old_sha || '?'}→${r0.new_sha || '?'}${r0.restarting ? ' · daemon restarting in 2s' : ''}`
                : `Sync ${rk.node_id} failed: ${r0.error || 'error'}`);
            } catch (e) { setNotice('err', e.message); }
          }));
        } else {
          actTd.appendChild(el('span', 'fab-muted', 'local'));
        }
        tr.appendChild(actTd);
        rBody.appendChild(tr);
      });
      rTbl.appendChild(rBody);
      ringCard.appendChild(rTbl);
    }
    if (mems.length) {
      ringCard.appendChild(el('div', 'fab-subhead', 'FOREIGN RING MEMBERSHIPS'));
      const mTbl = el('table', 'fab-table');
      const mHead = el('thead');
      const mhr = el('tr');
      ['Ring ID', 'Slug', 'Master', 'My Rank', 'Broker', 'TLS'].forEach((h) => mhr.appendChild(el('th', '', h)));
      mHead.appendChild(mhr);
      mTbl.appendChild(mHead);
      const mBody = el('tbody');
      mems.forEach((m) => {
        const tr = el('tr');
        tr.appendChild(el('td', 'fab-mono', m.ring_id || '—'));
        tr.appendChild(el('td', '', m.slug || '—'));
        tr.appendChild(el('td', 'fab-mono', m.master_node || '—'));
        tr.appendChild(el('td', 'fab-mono', `#${m.assigned_rank || 2}`));
        tr.appendChild(el('td', 'fab-mono', m.broker_url || '—'));
        tr.appendChild(el('td', '', (m.tls_mode || 'none').toUpperCase()));
        mBody.appendChild(tr);
      });
      mTbl.appendChild(mBody);
      ringCard.appendChild(mTbl);
    }
    root.appendChild(ringCard);

    // 4. Compact Swarm CA & :8883 mTLS PKI Card (expandable cert table + firewall helper)
    const caCard = el('div', 'fab-card');
    const caHead = el('div', 'fab-card-head');
    caHead.appendChild(el('div', 'fab-card-title', 'SWARM CA & :8883 TLS 1.3 mTLS'));
    const caBadges = el('div', 'fab-row');
    caBadges.appendChild(chip(ca.initialized ? 'CA ACTIVE' : 'CA NOT INIT', ca.initialized ? 'ok' : 'muted'));
    if (ca.broker_ready) caBadges.appendChild(chip(`BROKER :${caHints.mtls_port || 8883} READY`, 'ok'));
    caBadges.appendChild(chip(`${ca.active_cert_count || 0} ACTIVE / ${ca.revoked_cert_count || 0} REVOKED`, 'accent'));
    caBadges.appendChild(btn(state.showCaDetails ? 'HIDE CA DETAILS ▴' : 'MANAGE CERTS & FIREWALL ▾', 'fab-btn-sm', () => {
      state.showCaDetails = !state.showCaDetails;
      render();
    }));
    caHead.appendChild(caBadges);
    caCard.appendChild(caHead);

    if (state.showCaDetails || !ca.initialized) {
      if (ca.ca_sha256_pin) {
        caCard.appendChild(el('div', 'fab-mono', `CA SHA-256 Pin: ${ca.ca_sha256_pin}`));
      }
      const caActs = el('div', 'fab-toolbar');
      caActs.appendChild(btn(ca.initialized ? 'REFRESH BROKER & ACL' : 'INIT SWARM CA & :8883 BROKER', 'fab-btn-sm fab-btn-ok', async () => {
        try {
          await apiPost('/api/swarm/ca/init', {});
          await refreshAll(false);
          setNotice('ok', 'Swarm Root CA, broker cert & Mosquitto :8883 mTLS config initialized');
        } catch (e) { setNotice('err', e.message); }
      }));
      caActs.appendChild(btn('COPY FIREWALL HELPER CMD', 'fab-btn-sm', async () => {
        const mp = (caHints && caHints.mtls_port) || 8883;
        const wp = (caHints && caHints.web_port) || 3000;
        const cmd = `bash scripts/infra/swarm_firewall_setup.sh --mtls-port ${mp} --web-port ${wp} --print-ps1`;
        const ok = await copyToClipboard(cmd);
        setNotice(ok ? 'ok' : 'err', ok
          ? `Copied firewall script command (ports ${mp}/${wp}) — see docs/SWARM_NETWORKING_AND_FIREWALL.md`
          : `Run: ${cmd}`);
      }));
      caCard.appendChild(caActs);

      const certs = ca.certs || [];
      if (certs.length) {
        const cTbl = el('table', 'fab-table');
        const cHead = el('thead');
        const chr = el('tr');
        ['Node CN', 'Ring ID', '8B Address', 'Serial', 'Status', 'Action'].forEach((h) => chr.appendChild(el('th', '', h)));
        cHead.appendChild(chr);
        cTbl.appendChild(cHead);
        const cBody = el('tbody');
        certs.forEach((c) => {
          const tr = el('tr');
          tr.appendChild(el('td', 'fab-mono', c.node_id || '—'));
          tr.appendChild(el('td', 'fab-mono', c.ring_id || '—'));
          tr.appendChild(el('td', 'fab-mono', c.addr || '—'));
          tr.appendChild(el('td', 'fab-mono', c.serial || '—'));
          const stTd = el('td');
          stTd.appendChild(chip(c.revoked ? 'REVOKED' : 'ACTIVE', c.revoked ? 'warn' : 'ok'));
          tr.appendChild(stTd);
          const actTd = el('td');
          if (!c.revoked) {
            actTd.appendChild(twoClickConfirm(`rev-${c.serial}`, 'REVOKE', 'CONFIRM REVOKE?', 'fab-btn-sm fab-btn-danger', async () => {
              try {
                await apiPost('/api/swarm/ca/revoke', { serial: c.serial });
                await refreshAll(false);
                setNotice('ok', `Revoked cert ${c.serial} (${c.node_id}) & reloaded CRL`);
              } catch (e) { setNotice('err', e.message); }
            }));
          } else {
            actTd.appendChild(el('span', 'fab-muted', 'CRL listed'));
          }
          tr.appendChild(actTd);
          cBody.appendChild(tr);
        });
        cTbl.appendChild(cBody);
        caCard.appendChild(cTbl);
      }
    }
    root.appendChild(caCard);

    // 5. Tier B Recruit Gate (stays compact when empty, expands automatically when pending/cooldowns exist)
    const recCard = el('div', 'fab-card');
    const recHead = el('div', 'fab-card-head');
    recHead.appendChild(el('div', 'fab-card-title', `TIER B RECRUIT GATE (${(recruits.pending || []).length} PENDING)`));
    recHead.appendChild(chip(`POLICY: ${(recruits.policy || 'ask_operator').toUpperCase()}`, 'accent'));
    recCard.appendChild(recHead);

    const pending = recruits.pending || [];
    if (!pending.length) {
      recCard.appendChild(el('div', 'fab-muted', 'No pending recruit requests. Expired or denied nodes automatically enter increasing Fibonacci backoff cooldown.'));
    } else {
      const tbl = el('table', 'fab-table');
      const thead = el('thead');
      const hr = el('tr');
      ['From Node', 'Cluster', 'Broker / TLS', 'Reason', 'Expires In', 'Tier B Decision'].forEach((h) => hr.appendChild(el('th', '', h)));
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tbody = el('tbody');
      pending.forEach((req) => {
        const tr = el('tr');
        tr.appendChild(el('td', 'fab-mono', req.from_node));
        tr.appendChild(el('td', '', req.cluster_id));
        tr.appendChild(el('td', 'fab-mono', `${req.broker} (${req.tls_mode || 'none'})`));
        tr.appendChild(el('td', '', req.reason || '—'));
        tr.appendChild(el('td', 'fab-mono', fmtSec(req.remaining_sec)));
        const actTd = el('td', 'fab-row');
        actTd.appendChild(btn('ACCEPT', 'fab-btn-sm fab-btn-ok', async () => {
          try {
            await apiPost('/api/swarm/recruits/accept', { request_id: req.request_id });
            await refreshAll(true);
            setNotice('ok', `Accepted recruit from ${req.from_node}`);
          } catch (e) { setNotice('err', e.message); }
        }));
        actTd.appendChild(btn('DENY', 'fab-btn-sm fab-btn-danger', async () => {
          try {
            const res = await apiPost('/api/swarm/recruits/deny', { request_id: req.request_id, reason: 'operator_denied' });
            await refreshAll(true);
            const cd = res.cooldown || {};
            setNotice('ok', `Denied ${req.from_node} — Fibonacci cooldown ${fmtSec(cd.cooldown_sec)} (step ${cd.fib_step}x)`);
          } catch (e) { setNotice('err', e.message); }
        }));
        tr.appendChild(actTd);
        tbody.appendChild(tr);
      });
      tbl.appendChild(tbody);
      recCard.appendChild(tbl);
    }

    const cooldowns = recruits.cooldowns || [];
    if (cooldowns.length) {
      recCard.appendChild(el('div', 'fab-subhead', 'FIBONACCI ANTI-SPAM COOLDOWNS'));
      const cdTbl = el('table', 'fab-table');
      const cdHead = el('thead');
      const chr = el('tr');
      ['Node', 'Misses', 'Fibonacci Multiplier', 'Remaining', 'Reason', 'Action'].forEach((h) => chr.appendChild(el('th', '', h)));
      cdHead.appendChild(chr);
      cdTbl.appendChild(cdHead);
      const cdBody = el('tbody');
      cooldowns.forEach((cd) => {
        const tr = el('tr');
        tr.appendChild(el('td', 'fab-mono', cd.from_node));
        tr.appendChild(el('td', '', String(cd.miss_count || 0)));
        tr.appendChild(el('td', '', `${cd.fib_step || 1}x (${fmtSec(cd.cooldown_sec)})`));
        tr.appendChild(el('td', 'fab-mono', cd.active ? fmtSec(cd.remaining_sec) : 'EXPIRED'));
        tr.appendChild(el('td', '', cd.last_reason || '—'));
        const actTd = el('td');
        actTd.appendChild(btn('CLEAR COOLDOWN', 'fab-btn-sm', async () => {
          try {
            await apiPost('/api/swarm/recruits/clear-cooldown', { from_node: cd.from_node });
            await refreshAll(true);
            setNotice('ok', `Cleared cooldown for ${cd.from_node}`);
          } catch (e) { setNotice('err', e.message); }
        }));
        tr.appendChild(actTd);
        cdBody.appendChild(tr);
      });
      cdTbl.appendChild(cdBody);
      recCard.appendChild(cdTbl);
    }
    root.appendChild(recCard);

    // 4. Registered Endpoints & Swarm Peers Grid
    const epCard = el('div', 'fab-card');
    const epHead = el('div', 'fab-card-head');
    const eps = epList(reg);
    epHead.appendChild(el('div', 'fab-card-title', `REGISTERED ENDPOINTS (${eps.length})`));
    const pinId = reg.session_pin || '';
    if (pinId) epHead.appendChild(chip(`PINNED: ${pinId}`, 'warn'));
    epHead.appendChild(btn('+ ADD ENDPOINT', 'fab-btn-sm fab-btn-ok', () => {
      state.editingId = null;
      activeTab = 'wizard';
      render();
    }));
    epCard.appendChild(epHead);

    const epGrid = el('div', 'fab-ep-grid');
    eps.forEach((ep) => {
      const card = el('div', 'fab-ep-card' + (ep.enabled ? '' : ' disabled'));
      const top = el('div', 'fab-card-head');
      top.appendChild(el('div', 'fab-ep-name', ep.label || ep.id));
      const tags = el('div', 'fab-row');
      tags.appendChild(chip((ep.kind || 'local').toUpperCase(), 'accent'));
      const th = ep.tier_hint !== undefined ? ep.tier_hint : ep.tier;
      if (th !== undefined && th !== null) tags.appendChild(chip(`T${th}`, 'muted'));
      if (ep.share_with_swarm) tags.appendChild(chip('SHARED', 'ok'));
      if (ep.tls && (ep.tls.cert_file || ep.tls.ca_file)) tags.appendChild(chip('mTLS', 'ok'));
      if (ep.auth && ep.auth.secret_ref) tags.appendChild(chip(`KEY:${ep.auth.secret_ref}`, 'muted'));
      top.appendChild(tags);
      card.appendChild(top);

      card.appendChild(el('div', 'fab-mono', ep.url || ''));
      const meta = [];
      if (ep.model) meta.push(`model: ${ep.model}`);
      const ctxVal = ep.context_window || ep.ctx;
      if (ctxVal) meta.push(`ctx: ${ctxVal}`);
      if (ep.concurrency && ep.concurrency.mode) meta.push(`fifo: ${ep.concurrency.mode}`);
      if (ep.benchmark && ep.benchmark.tok_per_sec) meta.push(`${ep.benchmark.tok_per_sec} tok/s · TTFT ${ep.benchmark.ttft_ms}ms`);
      card.appendChild(el('div', 'fab-muted', meta.join(' · ') || 'No metadata'));

      const acts = el('div', 'fab-row fab-ep-actions');
      acts.appendChild(btn(pinId === ep.id ? 'UNPIN' : 'PIN', 'fab-btn-sm', async () => {
        try {
          const r = await apiPost('/api/endpoints/pin', { id: pinId === ep.id ? 'clear' : ep.id });
          if (r.registry) state.registry = r.registry;
          setNotice('ok', pinId === ep.id ? 'Session pin cleared' : `Pinned session to ${ep.id}`);
        } catch (e) { setNotice('err', e.message); }
      }));
      acts.appendChild(btn('PROBE', 'fab-btn-sm', async () => {
        try {
          const r = await apiPost('/api/endpoints/probe', { id: ep.id });
          await refreshAll(true);
          setNotice(r.online ? 'ok' : 'err', `${ep.id}: ${r.online ? `ONLINE (${r.latency_ms}ms)` : 'OFFLINE'}`);
        } catch (e) { setNotice('err', e.message); }
      }));
      acts.appendChild(btn('BENCH', 'fab-btn-sm', async () => {
        setNotice('ok', `Benchmarking ${ep.id}...`);
        try {
          const r = await apiPost('/api/endpoints/benchmark', { id: ep.id });
          await refreshAll(true);
          setNotice('ok', `${ep.id}: ${r.tok_per_sec ?? '—'} tok/s · TTFT ${r.ttft_ms ?? '—'}ms`);
        } catch (e) { setNotice('err', e.message); }
      }));
      acts.appendChild(btn('EDIT', 'fab-btn-sm', () => {
        state.editingId = ep.id;
        activeTab = 'wizard';
        render();
      }));
      acts.appendChild(twoClickConfirm(`rm-${ep.id}`, 'REMOVE', 'CONFIRM?', 'fab-btn-sm fab-btn-danger', async () => {
        try {
          const r = await apiDelete(`/api/endpoints/registry/${encodeURIComponent(ep.id)}`);
          if (r.registry) state.registry = r.registry;
          setNotice('ok', `Removed endpoint '${ep.id}'`);
        } catch (e) { setNotice('err', e.message); }
      }));
      card.appendChild(acts);
      epGrid.appendChild(card);
    });
    epCard.appendChild(epGrid);
    root.appendChild(epCard);
  }

  // ── Tab 2: Add / Edit Endpoint Wizard ─────────────────────────────────────

  function renderWizardTab(root) {
    const reg = state.registry || { endpoints: {} };
    const existing = state.editingId ? epList(reg).find((e) => e.id === state.editingId) : null;
    const preset = PRESETS[state.wizardPreset] || PRESETS.standalone_shared;

    const card = el('div', 'fab-card');
    const head = el('div', 'fab-card-head');
    head.appendChild(el('div', 'fab-card-title', existing ? `EDIT ENDPOINT · ${existing.id}` : 'ADD ENDPOINT WIZARD (4 PATHS)'));
    if (existing) {
      head.appendChild(btn('NEW ENDPOINT', 'fab-btn-sm', () => { state.editingId = null; render(); }));
    }
    card.appendChild(head);

    if (!existing) {
      const pRow = el('div', 'fab-toolbar');
      [
        ['local_managed', '1 · Local Managed'],
        ['standalone_shared', '2 · Standalone LAN / Tailscale'],
        ['cloud_api', '3 · Cloud OpenAI-Compat API'],
        ['ssh_worker', '4 · SSH / ProxyJump Worker'],
      ].forEach(([pid, plabel]) => {
        pRow.appendChild(btn(plabel, 'fab-btn-sm' + (state.wizardPreset === pid ? ' fab-btn-ok' : ''), () => {
          state.wizardPreset = pid;
          render();
        }));
      });
      card.appendChild(pRow);
    }

    const src = existing || preset;
    const iId = textInput('fabEpId', existing ? existing.id : '', 'e.g. hiram-gpu or openrouter-sonnet');
    if (existing) iId.readOnly = true;
    const iLabel = textInput('fabEpLabel', existing ? existing.label : '', 'Human-friendly display name');
    const iKind = selectInput('fabEpKind', ['local_managed', 'standalone_shared', 'cloud_api', 'swarm_peer'], src.kind || 'standalone_shared');
    const iTier = selectInput('fabEpTier', ['0', '1', '2', '3'], String(src.tier ?? 1));
    const iUrl = textInput('fabEpUrl', src.url || '', 'http://100.x.y.z:8080 or https://openrouter.ai/api/v1');
    const iAdvUrl = textInput('fabEpAdvUrl', existing ? existing.advertise_url : '', 'Reachable peer URL (for swarm manifest)');
    const iWebUrl = textInput('fabEpWebUrl', existing ? existing.lodge_web_url : '', 'http://peer:3000 (enables direct HTTP FIFO leases)');
    const iFmt = selectInput('fabEpFmt', ['llamacpp', 'openai_compat', 'ollama'], src.api_format || 'openai_compat');
    const iModel = textInput('fabEpModel', existing ? existing.model : '', 'qwen3.8-27b or google/gemini-2.5-flash');
    const iCtx = textInput('fabEpCtx', existing ? existing.ctx : 16384, '16384', 'number');
    const iHw = textInput('fabEpHw', existing ? existing.hardware : '', 'Dual RTX 3060 / Cloud API / SBC');

    const refOpts = [{ value: '', label: '(none — no auth)' }].concat(state.secretRefs.map((r) => ({ value: r, label: r })));
    const curRef = existing && existing.auth ? existing.auth.secret_ref || '' : '';
    if (curRef && !state.secretRefs.includes(curRef)) refOpts.push({ value: curRef, label: curRef });
    const iAuthRef = selectInput('fabEpAuthRef', refOpts, curRef);

    const iConcMode = selectInput('fabEpConc', ['exclusive_1slot', 'multi_slot', 'cloud_concurrent'],
      (existing && existing.concurrency && existing.concurrency.mode) || src.concurrency_mode || 'exclusive_1slot');
    const iSlots = textInput('fabEpSlots', (existing && existing.concurrency && existing.concurrency.max_slots) || src.max_slots || 1, '1', 'number');

    const iCa = textInput('fabEpCa', existing && existing.tls ? existing.tls.ca_file : '', '/etc/lodge/certs/ca.crt (optional mTLS)');
    const iCert = textInput('fabEpCert', existing && existing.tls ? existing.tls.cert_file : '', '/etc/lodge/certs/client.crt');
    const iKey = textInput('fabEpKey', existing && existing.tls ? existing.tls.key_file : '', '/etc/lodge/certs/client.key');

    const chkEnabled = document.createElement('input');
    chkEnabled.type = 'checkbox';
    chkEnabled.checked = existing ? existing.enabled !== false : true;
    const chkShare = document.createElement('input');
    chkShare.type = 'checkbox';
    chkShare.checked = existing ? !!existing.share_with_swarm : !!src.share_with_swarm;
    const chkHuman = document.createElement('input');
    chkHuman.type = 'checkbox';
    chkHuman.checked = !!(existing && existing.concurrency && existing.concurrency.reserve_human_slot);

    const grid = el('div', 'fab-form-grid');
    grid.appendChild(field('Endpoint ID', iId));
    grid.appendChild(field('Display Label', iLabel));
    grid.appendChild(field('Endpoint Kind', iKind));
    grid.appendChild(field('Tier (0-3)', iTier));
    grid.appendChild(field('Inference URL', iUrl));
    grid.appendChild(field('Swarm Advertise URL', iAdvUrl));
    grid.appendChild(field('Peer Lodge Web URL (HTTP FIFO)', iWebUrl));
    grid.appendChild(field('API Format', iFmt));
    grid.appendChild(field('Model ID', iModel));
    grid.appendChild(field('Context Window', iCtx));
    grid.appendChild(field('Hardware Notes', iHw));
    grid.appendChild(field('Bearer Secret Ref (keys.conf)', iAuthRef));
    grid.appendChild(field('FIFO Concurrency Mode', iConcMode));
    grid.appendChild(field('Max Concurrent Slots', iSlots));
    grid.appendChild(field('mTLS CA File', iCa));
    grid.appendChild(field('mTLS Client Cert', iCert));
    grid.appendChild(field('mTLS Client Key', iKey));
    card.appendChild(grid);

    const toggles = el('div', 'fab-toolbar');
    const mkToggle = (cb, lbl) => {
      const l = el('label', 'fab-check');
      l.appendChild(cb);
      l.appendChild(el('span', '', lbl));
      return l;
    };
    toggles.appendChild(mkToggle(chkEnabled, 'Enabled'));
    toggles.appendChild(mkToggle(chkShare, 'Share with Swarm'));
    toggles.appendChild(mkToggle(chkHuman, 'Reserve Human Slot (multi_slot)'));
    card.appendChild(toggles);

    const saveRow = el('div', 'fab-toolbar');
    saveRow.appendChild(btn('SAVE ENDPOINT', 'fab-btn-ok', async () => {
      try {
        const ref = iAuthRef.value;
        const r = await apiPost('/api/endpoints/registry', {
          id: iId.value.trim(),
          label: iLabel.value.trim() || iId.value.trim(),
          kind: iKind.value,
          tier: parseInt(iTier.value, 10),
          enabled: chkEnabled.checked,
          url: iUrl.value.trim(),
          advertise_url: iAdvUrl.value.trim(),
          lodge_web_url: iWebUrl.value.trim(),
          api_format: iFmt.value,
          model: iModel.value.trim(),
          ctx: parseInt(iCtx.value, 10) || 16384,
          hardware: iHw.value.trim(),
          share_with_swarm: chkShare.checked,
          auth: { type: ref ? 'bearer' : 'none', secret_ref: ref },
          tls: { ca_file: iCa.value.trim(), cert_file: iCert.value.trim(), key_file: iKey.value.trim(), verify: true },
          concurrency: {
            mode: iConcMode.value,
            max_slots: parseInt(iSlots.value, 10) || 1,
            reserve_human_slot: chkHuman.checked,
          },
        });
        if (r.registry) state.registry = r.registry;
        state.editingId = null;
        activeTab = 'topology';
        setNotice('ok', `Saved endpoint '${iId.value.trim()}'`);
      } catch (e) { setNotice('err', e.message); }
    }));
    card.appendChild(saveRow);
    root.appendChild(card);

    // Write-only Secret Ref Saver (0600 keys.conf — values never returned)
    const secCard = el('div', 'fab-card');
    secCard.appendChild(el('div', 'fab-card-title', 'WRITE-ONLY API KEY VAULT (.george/keys.conf · mode 0600)'));
    const sGrid = el('div', 'fab-form-grid');
    const sKeyName = textInput('fabSecKey', '', 'OPENROUTER_API_KEY');
    const sKeyVal = textInput('fabSecVal', '', 'sk-or-v1-... (never displayed again)', 'password');
    sGrid.appendChild(field('Key Name (UPPER_SNAKE_CASE)', sKeyName));
    sGrid.appendChild(field('Secret Value (write-only)', sKeyVal));
    secCard.appendChild(sGrid);
    secCard.appendChild(btn('SAVE SECRET TO KEYS.CONF', 'fab-btn-sm fab-btn-ok', async () => {
      try {
        await apiPost('/api/endpoints/secret-ref', { key_name: sKeyName.value.trim(), value: sKeyVal.value });
        sKeyVal.value = '';
        await refreshAll(true);
        setNotice('ok', `Stored secret ref '${sKeyName.value.trim()}' in keys.conf (0600)`);
      } catch (e) { setNotice('err', e.message); }
    }));
    root.appendChild(secCard);
  }

  // ── Tab 3: Responsibility Router & Experiment Lab ─────────────────────────

  function renderRouterTab(root) {
    const reg = state.registry || { endpoints: {}, objectives: {}, experiments: {} };
    const eps = epList(reg);
    const objs = reg.objectives || {};
    const exps = reg.experiments || {};

    // 1. Session Pin + Experiments Bar
    const expCard = el('div', 'fab-card');
    expCard.appendChild(el('div', 'fab-card-title', 'EXPERIMENT LAB & SESSION PIN'));
    const pinRow = el('div', 'fab-toolbar');
    const pinOpts = [{ value: 'clear', label: '(Auto — use objective matrix)' }].concat(
      eps.map((e) => ({ value: e.id, label: `${e.label || e.id} (${e.model || e.kind})` }))
    );
    const pinSel = selectInput('fabPinSel', pinOpts, reg.session_pin || 'clear');
    pinRow.appendChild(field('Quick Session Pin', pinSel));
    pinRow.appendChild(btn('APPLY PIN', 'fab-btn-sm fab-btn-ok', async () => {
      try {
        const r = await apiPost('/api/endpoints/pin', { id: pinSel.value });
        if (r.registry) state.registry = r.registry;
        setNotice('ok', pinSel.value === 'clear' ? 'Session pin cleared' : `Pinned to ${pinSel.value}`);
      } catch (e) { setNotice('err', e.message); }
    }));
    pinRow.appendChild(btn('BENCHMARK FLEET', 'fab-btn-sm', async () => {
      setNotice('ok', 'Running live streaming micro-benchmark across enabled endpoints...');
      try {
        await apiPost('/api/endpoints/benchmark', {});
        await refreshAll(true);
        setNotice('ok', 'Fleet micro-benchmark complete');
      } catch (e) { setNotice('err', e.message); }
    }));
    pinRow.appendChild(btn('ROLLBACK BASELINE', 'fab-btn-sm fab-btn-danger', async () => {
      try {
        const r = await apiPost('/api/endpoints/experiments/rollback', {});
        if (r.registry) state.registry = r.registry;
        setNotice('ok', 'Rolled back objective matrix to previous baseline');
      } catch (e) { setNotice('err', e.message); }
    }));
    expCard.appendChild(pinRow);

    const saveExpRow = el('div', 'fab-toolbar');
    const expNameIn = textInput('fabExpName', '', 'e.g. e2b-triage-27b-coding');
    saveExpRow.appendChild(expNameIn);
    saveExpRow.appendChild(btn('SAVE EXPERIMENT PROFILE', 'fab-btn-sm', async () => {
      try {
        const r = await apiPost('/api/endpoints/experiments', { name: expNameIn.value.trim() });
        if (r.registry) state.registry = r.registry;
        setNotice('ok', `Saved experiment profile '${expNameIn.value.trim()}'`);
      } catch (e) { setNotice('err', e.message); }
    }));
    Object.keys(exps).forEach((name) => {
      saveExpRow.appendChild(btn(`ACTIVATE: ${name}`, 'fab-btn-sm fab-btn-ok', async () => {
        try {
          const r = await apiPost('/api/endpoints/experiments/activate', { name });
          if (r.registry) state.registry = r.registry;
          setNotice('ok', `Activated experiment '${name}'`);
        } catch (e) { setNotice('err', e.message); }
      }));
    });
    expCard.appendChild(saveExpRow);
    root.appendChild(expCard);

    // 2. Objective-to-Endpoint Cascade Matrix
    const matCard = el('div', 'fab-card');
    matCard.appendChild(el('div', 'fab-card-title', 'RESPONSIBILITY ROUTING MATRIX (SUPPORTS :idle, :local, :remote, :cheap, :fast)'));
    const tbl = el('table', 'fab-table');
    const thead = el('thead');
    const hr = el('tr');
    ['Objective', 'Cascade Spec', 'Action'].forEach((h) => hr.appendChild(el('th', '', h)));
    thead.appendChild(hr);
    tbl.appendChild(thead);
    const tbody = el('tbody');
    OBJECTIVES.forEach((obj) => {
      const tr = el('tr');
      tr.appendChild(el('td', 'fab-mono', obj));
      const specVal = Array.isArray(objs[obj]) ? objs[obj].join(',') : (objs[obj] || '');
      const inp = textInput('', specVal, 'e.g. 2:idle,1 or edge-local,swarm-primary');
      const tdIn = el('td');
      tdIn.appendChild(inp);
      tr.appendChild(tdIn);
      const tdAct = el('td');
      tdAct.appendChild(btn('SAVE', 'fab-btn-sm', async () => {
        try {
          await apiPost('/api/endpoints/assign', { objective: obj, spec: inp.value.trim() });
          await refreshAll(true);
          setNotice('ok', `Updated '${obj}' -> ${inp.value.trim()}`);
        } catch (e) { setNotice('err', e.message); }
      }));
      tr.appendChild(tdAct);
      tbody.appendChild(tr);
    });
    tbl.appendChild(tbody);
    matCard.appendChild(tbl);
    root.appendChild(matCard);

    // 3. Live Micro-Benchmark Comparison Table
    const bCard = el('div', 'fab-card');
    bCard.appendChild(el('div', 'fab-card-title', 'FLEET BENCHMARK COMPARISON'));
    const bTbl = el('table', 'fab-table');
    const bHead = el('thead');
    const bhr = el('tr');
    ['Endpoint', 'Model', 'TTFT', 'Throughput', 'JSON Tools', 'Vision'].forEach((h) => bhr.appendChild(el('th', '', h)));
    bHead.appendChild(bhr);
    bTbl.appendChild(bHead);
    const bBody = el('tbody');
    eps.forEach((ep) => {
      const bm = ep.benchmark || {};
      const tr = el('tr');
      tr.appendChild(el('td', 'fab-mono', ep.id));
      tr.appendChild(el('td', '', ep.model || '—'));
      tr.appendChild(el('td', 'fab-mono', bm.ttft_ms != null ? `${bm.ttft_ms} ms` : '—'));
      tr.appendChild(el('td', 'fab-mono', bm.tok_per_sec != null ? `${bm.tok_per_sec} tok/s` : '—'));
      tr.appendChild(el('td', '', bm.tool_json_ok === true ? 'PASS' : bm.tool_json_ok === false ? 'FAIL' : '—'));
      tr.appendChild(el('td', '', bm.vision_ok === true ? 'PASS' : bm.vision_ok === false ? 'FAIL' : '—'));
      bBody.appendChild(tr);
    });
    bTbl.appendChild(bBody);
    bCard.appendChild(bTbl);
    root.appendChild(bCard);
  }

  // ── Tab 4: Live Distributed FIFO & Bounded Peer State Monitor ─────────────

  function renderFifoTab(root) {
    const ls = state.leases || { max_tracked_peers: 16, tracked_peer_count: 0, peers: [], endpoints: [] };

    // 1. Bounded Peer State Table
    const pCard = el('div', 'fab-card');
    const pHead = el('div', 'fab-card-head');
    pHead.appendChild(el('div', 'fab-card-title', `BOUNDED PEER STATE TABLE (${ls.tracked_peer_count || 0} / ${ls.max_tracked_peers || 16} PEERS)`));
    pHead.appendChild(el('div', 'fab-muted', 'Tracks tasks, priorities & conflicts across MQTT + Direct HTTP curl peers (LRU+TTL bounded)'));
    pCard.appendChild(pHead);

    const peers = ls.peers || [];
    if (!peers.length) {
      pCard.appendChild(el('div', 'fab-muted', 'No active or recent peer inference leases recorded yet.'));
    } else {
      const tbl = el('table', 'fab-table');
      const thead = el('thead');
      const hr = el('tr');
      ['Peer Node', 'Class', 'Transport', 'RTT (EWMA)', 'Endpoint', 'State', 'Task', 'Priority', 'Conflicts'].forEach((h) => hr.appendChild(el('th', '', h)));
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tbody = el('tbody');
      peers.forEach((p) => {
        const tr = el('tr');
        tr.appendChild(el('td', 'fab-mono', p.node_id + (p.pinned ? ' ★' : '')));
        tr.appendChild(el('td', '', p.compute_class || '—'));
        tr.appendChild(el('td', '', (p.transport || 'local').toUpperCase()));
        tr.appendChild(el('td', 'fab-mono', p.ewma_rtt_ms != null ? `${p.ewma_rtt_ms} ms` : '—'));
        tr.appendChild(el('td', 'fab-mono', p.endpoint_id || '—'));
        const stTd = el('td');
        stTd.appendChild(chip(p.state || 'IDLE', p.state === 'ACTIVE' ? 'ok' : (p.state === 'BACKPRESSURE' || p.state === 'OFFERED') ? 'warn' : 'muted'));
        tr.appendChild(stTd);
        tr.appendChild(el('td', 'fab-mono', p.task_id || '—'));
        tr.appendChild(el('td', 'fab-mono', String(p.priority ?? 0)));
        tr.appendChild(el('td', 'fab-mono', String(p.conflict_count ?? 0)));
        tbody.appendChild(tr);
      });
      tbl.appendChild(tbody);
      pCard.appendChild(tbl);
    }
    root.appendChild(pCard);

    // 2. Per-Endpoint FIFO Slot & Waiter Cards
    (ls.endpoints || []).forEach((ep) => {
      const card = el('div', 'fab-card');
      const head = el('div', 'fab-card-head');
      head.appendChild(el('div', 'fab-card-title', `SLOT ARBITER · ${ep.endpoint_id}`));
      const badges = el('div', 'fab-row');
      badges.appendChild(chip(ep.status || 'IDLE', ep.status === 'IDLE' ? 'ok' : ep.status === 'ACTIVE' ? 'accent' : 'warn'));
      badges.appendChild(chip(`${(ep.active_leases || []).length}/${ep.max_slots || 1} SLOTS`, 'muted'));
      badges.appendChild(chip((ep.mode || 'exclusive_1slot').toUpperCase(), 'muted'));
      head.appendChild(badges);
      card.appendChild(head);

      const active = ep.active_leases || [];
      if (active.length) {
        active.forEach((l) => {
          const rem = l.ttl_remaining_sec != null ? l.ttl_remaining_sec : Math.max(0, (l.expires_at || 0) - (ls.now || Math.floor(Date.now() / 1000)));
          const relStr = l.relationship ? ` · rel=${l.relationship}` : '';
          const prioStr = (l.raw_priority != null && l.raw_priority !== l.priority) ? `${l.raw_priority}->${l.priority}` : String(l.priority);
          const ringStr = l.ring_id ? ` · ring=${l.ring_id}` : '';
          card.appendChild(el('div', 'fab-mono', `${l.state || 'ACTIVE'} · ep#${l.lease_epoch || 0} · ${l.node_id} · task=${l.task_id} · prio=${prioStr}${relStr}${ringStr} · via=${l.transport} · ttl=${fmtSec(rem)}`));
        });
      }
      const waiters = ep.waiters || [];
      if (waiters.length) {
        waiters.forEach((w, idx) => {
          const relStr = w.relationship ? ` · rel=${w.relationship}` : '';
          const prioStr = (w.raw_priority != null && w.raw_priority !== w.priority) ? `${w.raw_priority}->${w.priority}` : String(w.priority);
          card.appendChild(el('div', 'fab-muted', `QUEUE #${idx + 1} · ${w.node_id} · task=${w.task_id} · prio=${prioStr}${relStr} · cap=${w.aging_cap ?? 89} · via=${w.transport}`));
        });
      }

      const ctrls = el('div', 'fab-toolbar');
      ['standby', 'drain', 'resume', 'unstick'].forEach((act) => {
        ctrls.appendChild(btn(act.toUpperCase(), 'fab-btn-sm' + (act === 'unstick' ? ' fab-btn-danger' : ''), async () => {
          try {
            await apiPost('/api/ipc/leases/control', { endpoint_id: ep.endpoint_id, action: act, reason: 'operator_console' });
            await refreshAll(true);
            setNotice('ok', `Endpoint '${ep.endpoint_id}' -> ${act.toUpperCase()}`);
          } catch (e) { setNotice('err', e.message); }
        }));
      });
      card.appendChild(ctrls);
      root.appendChild(card);
    });
  }

  // ── Tab 5: Autonomous Swarm Dialogue Settings & Live Feed (Phase D) ───────

  function fmtEpochShort(sec) {
    if (!sec) return '—';
    try {
      const d = new Date(Number(sec) * 1000);
      return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) + ' · ' + d.toLocaleDateString([], { month: 'short', day: 'numeric' });
    } catch (e) {
      return String(sec);
    }
  }

  function renderDialogueTab(root) {
    const cfg = state.dialogueConfig || {
      dialogue_mode: 'active',
      sweep_interval_sec: 600,
      wake_debounce_sec: 25,
      wake_cooldown_sec: 90,
      checkin_interval_sec: 28800,
      max_thread_messages: 10,
      max_react_turns_per_reply: 30,
      reply_timeout_sec: 420,
      daily_turn_budget: 24,
      lease_priority: 30,
      disabled_tools: [],
      require_memory_approval: false,
      discord_summary_on_master_close: true,
      novelty_overlap_cutoff: 0.72,
      delegate_sync_grace_sec: 15,
      delegate_await_timeout_sec: 600,
    };
    const threads = state.dialogueThreads || [];
    const tpls = state.dialogueTemplates || {};
    const peers = ((state.swarm || {}).peers || []).map((p) => p.node_id).filter(Boolean);

    // 0. Idle Living & William James Curiosity Engine Card
    const cur = state.curiosity || {
      profile: 'rhythmic',
      config: { profile: 'rhythmic', paused: false },
      gpu_idle_ready: false,
      gpu_idle_reason: 'loading',
      daily_turns_used: 0,
      daily_turn_budget: 60,
      pending_count: 0,
      pending: [],
      lora_trace_count: 0,
      recent_traces: [],
    };
    const curCfg = cur.config || {};
    const curCard = el('div', 'fab-card');
    const curHead = el('div', 'fab-card-head');
    curHead.appendChild(el('div', 'fab-card-title', 'IDLE LIVING & WILLIAM JAMES CURIOSITY ENGINE'));
    const curBadges = el('div', 'fab-row');
    const curActive = !curCfg.paused && cur.profile !== 'off';
    curBadges.appendChild(chip(curActive ? `LIVE · ${String(cur.profile || 'rhythmic').toUpperCase()}` : 'PAUSED / OFF', curActive ? 'ok' : 'warn'));
    curBadges.appendChild(chip(cur.gpu_idle_ready ? 'GPU IDLE READY' : `GPU: ${cur.gpu_idle_reason || 'BUSY'}`, cur.gpu_idle_ready ? 'ok' : 'muted'));
    curBadges.appendChild(chip(`TURNS: ${cur.daily_turns_used || 0}/${cur.daily_turn_budget || 0}`, 'accent'));
    curBadges.appendChild(chip(`QUEUE: ${cur.pending_count || 0}`, 'muted'));
    curBadges.appendChild(chip(`LORA TRACES: ${cur.lora_trace_count || 0}`, 'accent'));
    curHead.appendChild(curBadges);
    curCard.appendChild(curHead);

    // 4-Profile Schedule Switcher + Off
    const pGrid = el('div', 'fab-class-grid');
    [
      ['rhythmic', 'RHYTHMIC', '90m cadence · 5m GPU quiet dwell · 36 turns/day'],
      ['high_activity', 'HIGH ACTIVITY', '45m cadence · 3m GPU quiet dwell · 72 turns/day'],
      ['balanced_shift', 'BALANCED SHIFT', '3h cadence · 10m GPU quiet dwell · 24 turns/day'],
      ['circadian', 'CIRCADIAN', '90m waking (07-23h) · 1 pre-sleep reflection overnight'],
      ['off', 'OFF', 'Disable idle autonomous curiosity scheduler'],
    ].forEach(([pid, plabel, pdesc]) => {
      const b = el('button', 'fab-class-pill' + (cur.profile === pid ? ' active' : ''));
      b.type = 'button';
      b.appendChild(el('div', 'fab-class-name', plabel));
      b.appendChild(el('div', 'fab-class-desc', pdesc));
      b.addEventListener('click', async () => {
        try {
          const r = await apiPost('/api/swarm/curiosity/profile', { profile: pid });
          await refreshAll(false);
          setNotice('ok', `Curiosity schedule profile set to '${r.profile || pid}'`);
        } catch (e) { setNotice('err', e.message); }
      });
      pGrid.appendChild(b);
    });
    curCard.appendChild(pGrid);

    // Curiosity Quick Controls + Frequency Menu Toggle
    const curBar = el('div', 'fab-toolbar');
    curBar.appendChild(btn('MINE FRINGE SPARKS', 'fab-btn-sm', async () => {
      try {
        const r = await apiPost('/api/swarm/curiosity/action', { action: 'mine' });
        await refreshAll(false);
        setNotice('ok', `Mined ${r.mined || 0} candidate(s): +${r.added || 0} queued, ${r.deduped || 0} deduped`);
      } catch (e) { setNotice('err', e.message); }
    }));
    curBar.appendChild(btn('RUN CURIOSITY CYCLE NOW', 'fab-btn-sm fab-btn-ok', async () => {
      setNotice('ok', 'Dispatching peer-first curiosity cycle (P30 failback)...');
      try {
        const r = await apiPost('/api/swarm/curiosity/action', { action: 'run', force: true, peer: 'auto' });
        await refreshAll(false);
        if (r.skipped) setNotice('ok', `Curiosity skipped: ${r.reason}`);
        else setNotice('ok', `Curiosity dispatched (${r.mode || 'peer'} -> ${r.peer || 'solo'}, thread=${r.thread_id || '-'})`);
      } catch (e) { setNotice('err', e.message); }
    }));
    curBar.appendChild(btn(curActive ? 'PAUSE CURIOSITY' : 'RESUME CURIOSITY', curActive ? 'fab-btn-sm fab-btn-danger' : 'fab-btn-sm fab-btn-ok', async () => {
      try {
        await apiPost('/api/swarm/curiosity/action', { action: curActive ? 'pause' : 'resume' });
        await refreshAll(false);
        setNotice('ok', curActive ? 'Curiosity scheduler paused' : 'Curiosity scheduler resumed');
      } catch (e) { setNotice('err', e.message); }
    }));
    curBar.appendChild(btn(state.showPacingMenu ? 'HIDE FREQUENCY MENU ▴' : 'FREQUENCY & PACING ▾', 'fab-btn-sm', () => {
      state.showPacingMenu = !state.showPacingMenu;
      render();
    }));
    curBar.appendChild(btn(state.showCuriosityTraces ? 'HIDE LORA TRACES ▴' : `GROUNDED LORA TRACES (${cur.lora_trace_count || 0}) ▾`, 'fab-btn-sm', () => {
      state.showCuriosityTraces = !state.showCuriosityTraces;
      render();
    }));
    curCard.appendChild(curBar);

    // Adjustable Swarm / Idle Task Frequency & Pacing Menu
    if (state.showPacingMenu) {
      const effP = cur.effective_profile || {};
      const cCfg = cur.config || {};
      const dCfg = state.dialogueConfig || {};
      const pWrap = el('div', 'fab-dlg-item');
      pWrap.appendChild(el('div', 'fab-mono', 'Swarm & Idle Task Frequency Controls (0 = inherit profile default)'));
      const pForm = el('div', 'fab-form-grid');
      const fInterval = textInput('fabPaceInterval', String(cCfg.interval_sec_override || effP.interval_sec || 5400), '5400 (90m)');
      const fDwell = textInput('fabPaceDwell', String(cCfg.gpu_idle_dwell_override || effP.gpu_idle_dwell_sec || 300), '300 (5m)');
      const fBudget = textInput('fabPaceBudget', String(cCfg.daily_turn_budget_override || effP.daily_turn_budget || 36), '36');
      const fSweep = textInput('fabPaceSweep', String(dCfg.sweep_interval_sec || 900), '900 (15m)');
      const fCool = textInput('fabPaceCool', String(dCfg.wake_cooldown_sec || 240), '240 (4m)');
      const fCheckin = textInput('fabPaceCheckin', String(dCfg.checkin_interval_sec ?? 28800), '28800 (8h)');
      pForm.appendChild(field('Curiosity Interval (sec)', fInterval));
      pForm.appendChild(field('GPU Idle Dwell (sec)', fDwell));
      pForm.appendChild(field('Daily Turn Budget', fBudget));
      pForm.appendChild(field('Dialogue Sweep (sec)', fSweep));
      pForm.appendChild(field('Peer Wake Cooldown (sec)', fCool));
      pForm.appendChild(field('Check-In Interval (sec)', fCheckin));
      pWrap.appendChild(pForm);
      const pBtns = el('div', 'fab-toolbar');
      pBtns.appendChild(btn('APPLY FREQUENCY SETTINGS', 'fab-btn-sm fab-btn-ok', async () => {
        try {
          await apiPost('/api/swarm/curiosity/pace', {
            interval_sec: parseInt(fInterval.value, 10) || 0,
            dwell_sec: parseInt(fDwell.value, 10) || 0,
            daily_budget: parseInt(fBudget.value, 10) || 0,
            sweep_sec: parseInt(fSweep.value, 10) || 900,
            wake_cooldown_sec: parseInt(fCool.value, 10) || 240,
            checkin_sec: parseInt(fCheckin.value, 10) || 0,
          });
          await refreshAll(false);
          setNotice('ok', 'Updated Swarm & Idle Curiosity frequency controls');
        } catch (e) { setNotice('err', e.message); }
      }));
      pBtns.appendChild(btn('QUIET PRESET (3h / 20m sweep)', 'fab-btn-sm', async () => {
        try {
          await apiPost('/api/swarm/curiosity/pace', {
            interval_sec: 10800, dwell_sec: 600, daily_budget: 20, sweep_sec: 1200, wake_cooldown_sec: 360, checkin_sec: 43200,
          });
          await refreshAll(false);
          setNotice('ok', 'Applied Quiet frequency preset (3h curiosity · 20m sweep · 6m cooldown)');
        } catch (e) { setNotice('err', e.message); }
      }));
      pBtns.appendChild(btn('RESET DEFAULTS', 'fab-btn-sm fab-btn-danger', async () => {
        try {
          await apiPost('/api/swarm/curiosity/pace', { reset: true });
          await refreshAll(false);
          setNotice('ok', 'Reset frequency & pacing controls to profile defaults');
        } catch (e) { setNotice('err', e.message); }
      }));
      pWrap.appendChild(pBtns);
      curCard.appendChild(pWrap);
    }

    // Operator Seed Spark Bar
    const seedGrid = el('div', 'fab-form-grid');
    const sTopic = bindDraft(textInput('fabCurTopic', '', 'Seed a top-priority curiosity topic or question (private Owner DM on close)...'), 'curTopic', '');
    const sTpl = bindDraft(selectInput('fabCurTpl', [
      { value: 'hypothesis_debate', label: 'hypothesis_debate' },
      { value: 'cross_check_intel', label: 'cross_check_intel' },
      { value: 'peer_review', label: 'peer_review' },
      { value: 'pre_sleep_reflection', label: 'pre_sleep_reflection' },
    ], 'hypothesis_debate'), 'curTpl', 'hypothesis_debate');
    const sPeerOpts = [{ value: 'auto', label: 'Peer-First (auto idle peer)' }].concat(
      peers.map((p) => ({ value: p, label: `Prefer -> ${p}` }))
    );
    const sPeer = bindDraft(selectInput('fabCurPeer', sPeerOpts, 'auto'), 'curPeer', 'auto');
    const sTag = bindDraft(textInput('fabCurTag', 'curiosity', 'curiosity, architecture, trading...'), 'curTag', 'curiosity');
    seedGrid.appendChild(field('Operator Spark Topic', sTopic));
    seedGrid.appendChild(field('Template', sTpl));
    seedGrid.appendChild(field('Target Peer', sPeer));
    seedGrid.appendChild(field('Topic Tag', sTag));
    curCard.appendChild(seedGrid);

    const seedActs = el('div', 'fab-toolbar');
    seedActs.appendChild(btn('SEED OPERATOR SPARK', 'fab-btn-sm fab-btn-ok', async () => {
      const txt = sTopic.value.trim();
      if (!txt) { setNotice('err', 'Enter a curiosity spark topic first'); return; }
      try {
        const r = await apiPost('/api/swarm/curiosity/seed', {
          topic: txt,
          template: sTpl.value || 'hypothesis_debate',
          peer: sPeer.value || 'auto',
          topic_tag: sTag.value.trim() || 'curiosity',
        });
        state.drafts.curTopic = '';
        await refreshAll(false);
        setNotice('ok', `Seeded top-priority spark ${(r.spark && r.spark.spark_id) || ''} (queue=${r.queue_depth || 0})`);
      } catch (e) { setNotice('err', e.message); }
    }));
    curCard.appendChild(seedActs);

    // Pending Curiosity Queue Preview
    const pendingSparks = Array.isArray(cur.pending) ? cur.pending : [];
    if (pendingSparks.length) {
      const qList = el('div', 'fab-dlg-list');
      pendingSparks.slice(0, 6).forEach((sp) => {
        const row = el('div', 'fab-dlg-item');
        const rTop = el('div', 'fab-card-head');
        rTop.appendChild(el('div', 'fab-mono', `${sp.spark_id || ''} · ${sp.template || 'debate'} · salience=${sp.salience || 0.7}`));
        const rTags = el('div', 'fab-row');
        const src = String(sp.source || 'mined').toUpperCase();
        rTags.appendChild(chip(src, sp.operator_seeded ? 'ok' : 'accent'));
        if (sp.topic_tag) rTags.appendChild(chip(sp.topic_tag, 'muted'));
        if (sp.source_scene_id) rTags.appendChild(chip(`SCENE #${sp.source_scene_id}`, 'muted'));
        rTop.appendChild(rTags);
        row.appendChild(rTop);
        row.appendChild(el('div', 'fab-dlg-preview', sp.topic || ''));
        qList.appendChild(row);
      });
      curCard.appendChild(qList);
    } else {
      curCard.appendChild(el('div', 'fab-muted', 'Curiosity queue is empty — click MINE FRINGE SPARKS or seed an operator spark above.'));
    }

    if (state.showCuriosityTraces) {
      const traces = Array.isArray(cur.recent_traces) ? cur.recent_traces : [];
      const trList = el('div', 'fab-dlg-list');
      if (!traces.length) {
        trList.appendChild(el('div', 'fab-muted', 'No grounded LoRA curiosity traces recorded yet.'));
      } else {
        traces.slice(0, 8).forEach((tr) => {
          const tItem = el('div', 'fab-dlg-item');
          const tTop = el('div', 'fab-card-head');
          tTop.appendChild(el('div', 'fab-mono', `${tr.thread_id || ''} · peer=${tr.peer || '?'} · ${fmtEpochShort(tr.ts)}`));
          const tTags = el('div', 'fab-row');
          if (tr.topic_tag) tTags.appendChild(chip(tr.topic_tag, 'muted'));
          if (tr.scene_id) tTags.appendChild(chip(`VIVID SCENE #${tr.scene_id}`, 'ok'));
          tTags.appendChild(chip(`${(tr.anchors || []).length} ANCHORS`, 'accent'));
          tTop.appendChild(tTags);
          tItem.appendChild(tTop);
          tItem.appendChild(el('div', 'fab-dlg-preview', tr.preview || ''));
          trList.appendChild(tItem);
        });
      }
      curCard.appendChild(trList);
    }
    root.appendChild(curCard);

    // 0b. Swarm Proposals, Tier A/B Policy & Optional AGY Worker Guardrails Card
    const propData = state.proposals || { proposals: [], config: {}, agy_guardrails: {} };
    const pCfg = propData.config || {};
    const agyG = propData.agy_guardrails || {};
    const propItems = Array.isArray(propData.proposals) ? propData.proposals : [];
    const propCard = el('div', 'fab-card');
    const propHead = el('div', 'fab-card-head');
    propHead.appendChild(el('div', 'fab-card-title', 'SWARM PROPOSALS & TIER A/B REMEDIATION'));
    const propBadges = el('div', 'fab-row');
    propBadges.appendChild(chip(`GITEA HOST: ${propData.canonical_authority || 'local'}`, 'muted'));
    propBadges.appendChild(chip(
      pCfg.auto_remediate_tier_a ? `TIER A AUTO: ON (${propData.tier_a_runs_24h || 0}/${pCfg.tier_a_max_per_day ?? 2})` : 'TIER B MANUAL GATE',
      pCfg.auto_remediate_tier_a ? 'warn' : 'ok'
    ));
    const agyModelDefault = pCfg.agy_model || agyG.agy_model || 'gemini-4-neon-high';
    const knownAgyModels = Array.isArray(propData.known_agy_models) && propData.known_agy_models.length
      ? propData.known_agy_models.map((m) => ({ value: m.slug, label: m.label }))
      : [
          { value: 'gemini-4-neon-high', label: 'Gemini 4 Neon (High) [Default]' },
          { value: 'gemini-4-neon-xhigh', label: 'Gemini 4 Neon (XHigh)' },
          { value: 'gemini-4-neon-medium', label: 'Gemini 4 Neon (Medium)' },
          { value: 'gemini-4-neon-low', label: 'Gemini 4 Neon (Low)' },
          { value: 'gemini-4-carbon-high', label: 'Gemini 4 Carbon (High)' },
          { value: 'gemini-4-carbon-medium', label: 'Gemini 4 Carbon (Medium)' },
          { value: 'gemini-4-hydrogen-high', label: 'Gemini 4 Hydrogen (High)' },
          { value: 'gemini-pro-orchestrator-neon', label: 'Orchestrator (Neon)' },
          { value: 'gemini-pro-orchestrator', label: 'Orchestrator (Carbon)' },
        ];
    if (!knownAgyModels.some((m) => m.value === agyModelDefault)) {
      knownAgyModels.unshift({ value: agyModelDefault, label: `${agyModelDefault} (Custom)` });
    }
    propBadges.appendChild(chip(
      pCfg.agy_enabled
        ? `AGY: ${propData.agy_ready ? 'READY' : (propData.agy_status_reason || 'GATED')} · ${agyModelDefault} (${agyG.runs_24h || 0}/${agyG.max_runs_per_day ?? 6})`
        : 'AGY: OPTIONAL (OFF)',
      pCfg.agy_enabled && propData.agy_ready ? 'accent' : 'muted'
    ));
    propHead.appendChild(propBadges);
    propCard.appendChild(propHead);

    // Quick Policy Toggles Bar
    const propBar = el('div', 'fab-toolbar');
    const tierAOn = !!pCfg.auto_remediate_tier_a;
    propBar.appendChild(btn(
      tierAOn ? 'TIER A AUTO-REMEDIATE: ON' : 'TIER A AUTO-REMEDIATE: OFF',
      tierAOn ? 'fab-btn-sm fab-btn-danger' : 'fab-btn-sm',
      async () => {
        try {
          await apiPost('/api/swarm/proposals/config', { auto_remediate_tier_a: !tierAOn });
          await refreshAll(false);
          setNotice('ok', !tierAOn ? 'Tier A auto-remediation ENABLED (inherits remediation apply mode)' : 'Tier A auto-remediation DISABLED (Tier B confirmation required)');
        } catch (e) { setNotice('err', e.message); }
      }
    ));
    const reqRepro = pCfg.tier_a_require_repro !== false;
    propBar.appendChild(btn(
      reqRepro ? 'REQUIRE REPRO PROOF: ON' : 'REQUIRE REPRO PROOF: OFF',
      reqRepro ? 'fab-btn-sm fab-btn-ok' : 'fab-btn-sm',
      async () => {
        try {
          await apiPost('/api/swarm/proposals/config', { tier_a_require_repro: !reqRepro });
          await refreshAll(false);
          setNotice('ok', !reqRepro ? 'Empirical repro proof required for Tier A' : 'Empirical repro requirement relaxed');
        } catch (e) { setNotice('err', e.message); }
      }
    ));
    const agyOn = !!pCfg.agy_enabled;
    propBar.appendChild(btn(
      agyOn ? 'OPTIONAL AGY WORKER: ON' : 'OPTIONAL AGY WORKER: OFF',
      agyOn ? 'fab-btn-sm fab-btn-ok' : 'fab-btn-sm',
      async () => {
        try {
          await apiPost('/api/swarm/proposals/config', { agy_enabled: !agyOn });
          await refreshAll(false);
          setNotice('ok', !agyOn ? 'Optional AGY remediation worker enabled (within daily/cooldown guardrails)' : 'Optional AGY remediation worker disabled');
        } catch (e) { setNotice('err', e.message); }
      }
    ));
    propBar.appendChild(btn(state.showProposalGuardrails ? 'HIDE GUARDRAILS ▴' : 'AGY & POLICY GUARDRAILS ▾', 'fab-btn-sm', () => {
      state.showProposalGuardrails = !state.showProposalGuardrails;
      render();
    }));
    propCard.appendChild(propBar);

    if (state.showProposalGuardrails) {
      const gWrap = el('div', 'fab-dlg-item');
      const gForm = el('div', 'fab-form-grid');
      const gWorker = selectInput('fabPropWorker', [
        { value: 'lodge', label: 'lodge (local GPU ReAct)' },
        { value: 'agy', label: 'agy (Antigravity CLI)' },
        { value: 'auto', label: 'auto (AGY if within guardrails, else lodge)' },
      ], pCfg.default_worker_backend || 'lodge');
      const gAgyModel = selectInput('fabPropAgyModel', knownAgyModels, agyModelDefault);
      const gAgyCustom = textInput('fabPropAgyModelCustom', '', 'optional custom slug (overrides dropdown)');
      const gEffort = selectInput('fabPropEffort', [
        { value: 'low', label: 'low' },
        { value: 'medium', label: 'medium' },
        { value: 'high', label: 'high' },
        { value: 'xhigh', label: 'xhigh' },
        { value: 'max', label: 'max' },
      ], pCfg.agy_effort || 'high');
      const gAgyCap = textInput('fabPropAgyCap', String(pCfg.agy_max_runs_per_day ?? 6), '6');
      const gAgyCd = textInput('fabPropAgyCd', String(pCfg.agy_cooldown_sec ?? 300), '300');
      const gTierACap = textInput('fabPropTierACap', String(pCfg.tier_a_max_per_day ?? 2), '2');
      const gOwner = textInput('fabPropOwner', String(pCfg.canonical_gitea_owner || 'auto'), 'auto or node_id');
      gForm.appendChild(field('Default Worker Backend', gWorker));
      gForm.appendChild(field('AGY Default Model', gAgyModel));
      gForm.appendChild(field('AGY Custom Model Slug', gAgyCustom));
      gForm.appendChild(field('AGY Reasoning Effort', gEffort));
      gForm.appendChild(field('AGY Max Runs / 24h', gAgyCap));
      gForm.appendChild(field('AGY Cooldown (sec)', gAgyCd));
      gForm.appendChild(field('Tier A Max Runs / 24h', gTierACap));
      gForm.appendChild(field('Canonical Gitea Host', gOwner));
      gWrap.appendChild(gForm);
      const gBtns = el('div', 'fab-toolbar');
      gBtns.appendChild(btn('SAVE GUARDRAILS', 'fab-btn-sm fab-btn-ok', async () => {
        try {
          const chosenModel = gAgyCustom.value.trim() || gAgyModel.value;
          await apiPost('/api/swarm/proposals/config', {
            default_worker_backend: gWorker.value,
            agy_model: chosenModel,
            agy_effort: gEffort.value,
            agy_max_runs_per_day: parseInt(gAgyCap.value, 10) || 0,
            agy_cooldown_sec: parseInt(gAgyCd.value, 10) || 0,
            tier_a_max_per_day: parseInt(gTierACap.value, 10) || 0,
            canonical_gitea_owner: gOwner.value.trim() || 'auto',
          });
          await refreshAll(false);
          setNotice('ok', `Saved Swarm Proposal & AGY guardrails (model: ${chosenModel})`);
        } catch (e) { setNotice('err', e.message); }
      }));
      const sbOn = pCfg.agy_sandbox_exec !== false;
      gBtns.appendChild(btn(sbOn ? 'AGY SANDBOX EXEC: ON' : 'AGY SANDBOX EXEC: ACCEPT-EDITS ONLY', 'fab-btn-sm', async () => {
        try {
          await apiPost('/api/swarm/proposals/config', { agy_sandbox_exec: !sbOn });
          await refreshAll(false);
          setNotice('ok', !sbOn ? 'AGY worktree sandbox test execution enabled' : 'AGY restricted to accept-edits mode');
        } catch (e) { setNotice('err', e.message); }
      }));
      gWrap.appendChild(gBtns);
      propCard.appendChild(gWrap);
    }

    if (propItems.length) {
      const pList = el('div', 'fab-dlg-list');
      propItems.slice(0, 12).forEach((pr) => {
        const pRow = el('div', 'fab-dlg-item');
        const pTop = el('div', 'fab-card-head');
        pTop.appendChild(el('div', 'fab-mono', `${pr.accept_key || ''} · ${pr.title || ''}`));
        const pTags = el('div', 'fab-row');
        const stStr = String(pr.status || 'pending_approval').toUpperCase();
        pTags.appendChild(chip(stStr, stStr === 'COMPLETED' ? 'ok' : (stStr === 'REJECTED' || stStr === 'FAILED' ? 'err' : 'accent')));
        pTags.appendChild(chip(pr.repro_verified ? 'REPRO VERIFIED' : 'UNVERIFIED', pr.repro_verified ? 'ok' : 'warn'));
        if (pr.gitea_issue) pTags.appendChild(chip(`GITEA #${pr.gitea_issue}`, 'muted'));
        if (pr.worker_backend) {
          const wLbl = pr.worker_backend === 'agy' && pr.agy_model ? `WORKER: agy (${pr.agy_model})` : `WORKER: ${pr.worker_backend}`;
          pTags.appendChild(chip(wLbl, 'muted'));
        }
        if (Array.isArray(pr.corroborations) && pr.corroborations.length > 1) {
          pTags.appendChild(chip(`${pr.corroborations.length} NODES`, 'ok'));
        }
        pTop.appendChild(pTags);
        pRow.appendChild(pTop);
        const fList = Array.isArray(pr.files) && pr.files.length ? `Files: ${pr.files.join(', ')}` : '';
        const evTxt = pr.repro_summary || pr.recommended_fix || '';
        pRow.appendChild(el('div', 'fab-dlg-preview', [fList, evTxt].filter(Boolean).join(' — ')));
        if (pr.status === 'pending_approval') {
          const pActs = el('div', 'fab-toolbar');
          pActs.appendChild(btn('ACCEPT (LODGE)', 'fab-btn-sm fab-btn-ok', async () => {
            try {
              const r = await apiPost('/api/swarm/proposals/action', { key: pr.accept_key, action: 'accept', worker_backend: 'lodge' });
              await refreshAll(false);
              setNotice('ok', `Accepted ${pr.accept_key} -> local remediation task ${r.task_id || ''}`);
            } catch (e) { setNotice('err', e.message); }
          }));
          if (pCfg.agy_enabled) {
            const pModelSel = selectInput(`fabPropModel_${pr.accept_key}`, knownAgyModels, agyModelDefault);
            pModelSel.style.maxWidth = '210px';
            pModelSel.style.fontSize = '10px';
            pModelSel.style.padding = '3px 6px';
            pActs.appendChild(pModelSel);
            pActs.appendChild(btn('ACCEPT (AGY)', 'fab-btn-sm', async () => {
              try {
                const chosen = pModelSel.value || agyModelDefault;
                const r = await apiPost('/api/swarm/proposals/action', { key: pr.accept_key, action: 'accept', worker_backend: 'agy', agy_model: chosen });
                await refreshAll(false);
                setNotice('ok', `Accepted ${pr.accept_key} -> AGY (${r.agy_model || chosen}) remediation task ${r.task_id || ''}`);
              } catch (e) { setNotice('err', e.message); }
            }));
          }
          pActs.appendChild(btn('REJECT', 'fab-btn-sm fab-btn-danger', async () => {
            try {
              await apiPost('/api/swarm/proposals/action', { key: pr.accept_key, action: 'reject', reason: 'Rejected via Fabric Console' });
              await refreshAll(false);
              setNotice('ok', `Rejected ${pr.accept_key}`);
            } catch (e) { setNotice('err', e.message); }
          }));
          pRow.appendChild(pActs);
        }
        pList.appendChild(pRow);
      });
      propCard.appendChild(pList);
    } else {
      propCard.appendChild(el('div', 'fab-muted', 'No Swarm Proposals harvested yet — grounded [SWARM_PROPOSAL] blocks from Curiosity/Peer Reviews appear here with SP-XXXXXX Tier B/A controls.'));
    }
    root.appendChild(propCard);

    // 0c. Phase 4: Fleet Capability Matrix & Active Idle Peer Offload Card
    const offData = state.offload || { config: {}, fleet_matrix: [], pending: [], history: [] };
    const oCfg = offData.config || {};
    const oCard = el('div', 'fab-card');
    const oHead = el('div', 'fab-card-head');
    oHead.appendChild(el('div', 'fab-card-title', 'FLEET CAPABILITY MATRIX & IDLE PEER OFFLOAD'));
    const oBadges = el('div', 'fab-row');
    oBadges.appendChild(chip(
      oCfg.idle_helper_enabled !== false ? `HELPER: ON (${offData.helped_24h || 0}/${oCfg.max_helper_tasks_per_day ?? 12})` : 'HELPER: OFF',
      oCfg.idle_helper_enabled !== false ? 'ok' : 'muted'
    ));
    oBadges.appendChild(chip(
      oCfg.offload_enabled !== false ? `OFFLOAD: ON (${offData.offloaded_24h || 0}/${oCfg.max_offloads_per_day ?? 12})` : 'OFFLOAD: OFF',
      oCfg.offload_enabled !== false ? 'accent' : 'muted'
    ));
    oBadges.appendChild(chip(`BACKLOG: ${offData.pending_count || 0}`, 'muted'));
    oHead.appendChild(oBadges);
    oCard.appendChild(oHead);

    const oBar = el('div', 'fab-toolbar');
    const hOn = oCfg.idle_helper_enabled !== false;
    oBar.appendChild(btn(hOn ? 'VOLUNTEER IDLE GPU: ON' : 'VOLUNTEER IDLE GPU: OFF', hOn ? 'fab-btn-sm fab-btn-ok' : 'fab-btn-sm', async () => {
      try {
        await apiPost('/api/swarm/offload/config', { idle_helper_enabled: !hOn });
        await refreshAll(false);
        setNotice('ok', !hOn ? 'This node will volunteer its idle GPU to help peers' : 'Idle helper volunteering disabled');
      } catch (e) { setNotice('err', e.message); }
    }));
    const dOn = oCfg.offload_enabled !== false;
    oBar.appendChild(btn(dOn ? 'OFFLOAD STATELESS WORK: ON' : 'OFFLOAD STATELESS WORK: OFF', dOn ? 'fab-btn-sm fab-btn-ok' : 'fab-btn-sm', async () => {
      try {
        await apiPost('/api/swarm/offload/config', { offload_enabled: !dOn });
        await refreshAll(false);
        setNotice('ok', !dOn ? 'Stateless workload offloading enabled' : 'Stateless workload offloading paused');
      } catch (e) { setNotice('err', e.message); }
    }));
    const cOn = oCfg.cron_offload_enabled !== false;
    oBar.appendChild(btn(cOn ? 'CRON OFFLOAD CANARY: ON' : 'CRON OFFLOAD CANARY: OFF', cOn ? 'fab-btn-sm fab-btn-ok' : 'fab-btn-sm', async () => {
      try {
        await apiPost('/api/swarm/offload/config', { cron_offload_enabled: !cOn });
        await refreshAll(false);
        setNotice('ok', !cOn ? 'Stateless cron offload enabled (e.g. health_insurance_intel)' : 'Stateless cron offload paused (local-only)');
      } catch (e) { setNotice('err', e.message); }
    }));
    const pLoc = !!oCfg.prefer_local_when_idle;
    oBar.appendChild(btn(pLoc ? 'MODE: OVERFLOW ONLY' : 'MODE: LOAD-SPREAD TO IDLE PEER', 'fab-btn-sm', async () => {
      try {
        await apiPost('/api/swarm/offload/config', { prefer_local_when_idle: !pLoc });
        await refreshAll(false);
        setNotice('ok', !pLoc ? 'Switched to Overflow-Only (use peer only when local GPU busy)' : 'Switched to Active Load-Spreading (use idle peer proactively)');
      } catch (e) { setNotice('err', e.message); }
    }));
    oBar.appendChild(btn(state.showOffloadSettings ? 'HIDE OFFLOAD SETTINGS ▴' : 'OFFLOAD QUOTAS & QUEUE ▾', 'fab-btn-sm', () => {
      state.showOffloadSettings = !state.showOffloadSettings;
      render();
    }));
    oCard.appendChild(oBar);

    // Live Fleet Capability Matrix
    const matrix = Array.isArray(offData.fleet_matrix) ? offData.fleet_matrix : [];
    if (matrix.length) {
      const mList = el('div', 'fab-dlg-list');
      matrix.forEach((n) => {
        const mRow = el('div', 'fab-dlg-item');
        const mTop = el('div', 'fab-card-head');
        const titleTxt = `${n.node_id || '?'}${n.is_self ? ' (SELF)' : ''} · ${n.gpu_summary || 'CPU'} · ${n.active_model || 'n/a'} · ~${n.tok_per_sec || 0} tok/s`;
        mTop.appendChild(el('div', 'fab-mono', titleTxt));
        const mTags = el('div', 'fab-row');
        const hs = n.helper_status || {};
        const fifo = n.fifo_status || {};
        mTags.appendChild(chip(
          hs.willing_to_help ? 'WILLING TO HELP' : (hs.reason || 'BUSY').toUpperCase(),
          hs.willing_to_help ? 'ok' : 'muted'
        ));
        mTags.appendChild(chip(`FIFO: ${fifo.gpu_status || 'IDLE'} (${fifo.gpu_idle_sec || 0}s)`, (fifo.gpu_status || 'IDLE') === 'IDLE' ? 'ok' : 'warn'));
        if (!n.is_self && n.rtt_ms != null) mTags.appendChild(chip(`${Math.round(n.rtt_ms)}ms`, 'muted'));
        mTop.appendChild(mTags);
        mRow.appendChild(mTop);
        const toolsS = Array.isArray(n.tools) && n.tools.length ? `Tools: ${n.tools.join(', ')}` : '';
        const modsS = Array.isArray(n.modules) && n.modules.length ? `Modules: ${n.modules.join(', ')}` : '';
        const clsS = Array.isArray(hs.offloadable_classes) && hs.offloadable_classes.length ? `Classes: ${hs.offloadable_classes.join(', ')}` : '';
        mRow.appendChild(el('div', 'fab-dlg-preview', [clsS, toolsS, modsS].filter(Boolean).join(' · ')));
        mList.appendChild(mRow);
      });
      oCard.appendChild(mList);
    }

    if (state.showOffloadSettings) {
      const sWrap = el('div', 'fab-dlg-item');
      const sForm = el('div', 'fab-form-grid');
      const oMinIdle = textInput('fabOffMinIdle', String(oCfg.min_idle_sec_to_help ?? 180), '180');
      const oMaxHelp = textInput('fabOffMaxHelp', String(oCfg.max_helper_tasks_per_day ?? 12), '12');
      const oMaxOff = textInput('fabOffMaxOff', String(oCfg.max_offloads_per_day ?? 12), '12');
      const oExec = selectInput('fabOffExec', [
        { value: 'serial_wait', label: 'serial_wait (queue behind peer humans)' },
        { value: 'failback', label: 'failback (yield cleanly if preempted)' },
      ], oCfg.default_execution_class || 'serial_wait');
      sForm.appendChild(field('Min GPU Idle Dwell (sec)', oMinIdle));
      sForm.appendChild(field('Max Helper Tasks / 24h', oMaxHelp));
      sForm.appendChild(field('Max Offloads / 24h', oMaxOff));
      sForm.appendChild(field('Default Execution Class', oExec));
      sWrap.appendChild(sForm);
      const sBtns = el('div', 'fab-toolbar');
      sBtns.appendChild(btn('SAVE OFFLOAD QUOTAS', 'fab-btn-sm fab-btn-ok', async () => {
        try {
          await apiPost('/api/swarm/offload/config', {
            min_idle_sec_to_help: parseInt(oMinIdle.value, 10) || 180,
            max_helper_tasks_per_day: parseInt(oMaxHelp.value, 10) || 12,
            max_offloads_per_day: parseInt(oMaxOff.value, 10) || 12,
            default_execution_class: oExec.value,
          });
          await refreshAll(false);
          setNotice('ok', 'Saved idle offload quotas & policy');
        } catch (e) { setNotice('err', e.message); }
      }));
      sWrap.appendChild(sBtns);

      // Quick Idle Work-Stealing Backlog Enqueue Form
      const qForm = el('div', 'fab-form-grid');
      const qObj = bindDraft(textInput('fabOffObj', '', 'Queue a stateless research, code review, or backtest task for any idle peer...'), 'offObj', '');
      const qCls = bindDraft(selectInput('fabOffCls', [
        { value: 'web_research', label: 'web_research' },
        { value: 'code_review', label: 'code_review' },
        { value: 'summarization', label: 'summarization' },
        { value: 'doc_analysis', label: 'doc_analysis' },
        { value: 'backtest_sim', label: 'backtest_sim' },
        { value: 'vision_analysis', label: 'vision_analysis' },
      ], 'web_research'), 'offCls', 'web_research');
      const qCaps = bindDraft(textInput('fabOffCaps', 'web_search', 'web_search, research_sandbox, backtest_venv...'), 'offCaps', 'web_search');
      qForm.appendChild(field('Stateless Backlog Objective', qObj));
      qForm.appendChild(field('Workload Class', qCls));
      qForm.appendChild(field('Required Peer Caps (csv)', qCaps));
      sWrap.appendChild(qForm);
      const qBtns = el('div', 'fab-toolbar');
      qBtns.appendChild(btn('ENQUEUE FOR IDLE PEER', 'fab-btn-sm fab-btn-ok', async () => {
        const obj = qObj.value.trim();
        if (!obj) { setNotice('err', 'Enter an offload objective first'); return; }
        const caps = qCaps.value.split(',').map((s) => s.trim()).filter(Boolean);
        try {
          const r = await apiPost('/api/swarm/offload/enqueue', {
            objective: obj,
            workload_class: qCls.value || 'web_research',
            require_caps: caps,
            execution_class: 'failback',
          });
          state.drafts.offObj = '';
          await refreshAll(false);
          setNotice('ok', r.deduped ? 'Identical offload item already queued' : `Queued for idle peer (backlog=${r.queue_depth || 0})`);
        } catch (e) { setNotice('err', e.message); }
      }));
      sWrap.appendChild(qBtns);
      oCard.appendChild(sWrap);
    }
    root.appendChild(oCard);

    // 1. Autonomous Dialogue Mode & Hyperparameters Card
    const cfgCard = el('div', 'fab-card');
    const cfgHead = el('div', 'fab-card-head');
    cfgHead.appendChild(el('div', 'fab-card-title', 'AUTONOMOUS SWARM DIALOGUE ENGINE (v2.4)'));
    const cfgBadges = el('div', 'fab-row');
    const modeKind = cfg.dialogue_mode === 'active' ? 'ok' : cfg.dialogue_mode === 'off' ? 'warn' : 'accent';
    cfgBadges.appendChild(chip(`MODE: ${String(cfg.dialogue_mode || 'active').toUpperCase()}`, modeKind));
    cfgBadges.appendChild(chip(`BUDGET: ${cfg.daily_turn_budget}/24H`, 'muted'));
    cfgBadges.appendChild(chip(`DEBOUNCE: ${cfg.wake_debounce_sec}S`, 'muted'));
    cfgBadges.appendChild(chip(`LEASE: P${cfg.lease_priority}`, 'muted'));
    cfgBadges.appendChild(btn(state.showDialogueConfig ? 'HIDE HYPERPARAMETERS ▴' : '⚙ TUNE HYPERPARAMETERS ▾', 'fab-btn-sm', () => {
      state.showDialogueConfig = !state.showDialogueConfig;
      render();
    }));
    cfgHead.appendChild(cfgBadges);
    cfgCard.appendChild(cfgHead);

    // Quick Mode Selector Pills
    const mGrid = el('div', 'fab-class-grid');
    [
      ['off', 'OFF', 'No autonomous peer wake, sweep, or check-in'],
      ['passive', 'PASSIVE', 'Archive peer messages only; never auto-reply'],
      ['batch_only', 'BATCH ONLY', 'Reply on idle sweep only; no wake debounce'],
      ['active', 'ACTIVE', '25s wake debounce + idle sweep + P30 human yield'],
    ].forEach(([mid, mlabel, mdesc]) => {
      const b = el('button', 'fab-class-pill' + (cfg.dialogue_mode === mid ? ' active' : ''));
      b.type = 'button';
      b.appendChild(el('div', 'fab-class-name', mlabel));
      b.appendChild(el('div', 'fab-class-desc', mdesc));
      b.addEventListener('click', async () => {
        try {
          const r = await apiPost('/api/swarm/dialogue/config', { dialogue_mode: mid });
          if (r.config) state.dialogueConfig = r.config;
          setNotice('ok', `Dialogue mode set to '${mid}'`);
        } catch (e) { setNotice('err', e.message); }
      });
      mGrid.appendChild(b);
    });
    cfgCard.appendChild(mGrid);

    // Quick Operator Triggers
    const qBar = el('div', 'fab-toolbar');
    qBar.appendChild(btn('SWEEP PENDING THREADS', 'fab-btn-sm fab-btn-ok', async () => {
      setNotice('ok', 'Running idle thread sweep...');
      try {
        const r = await apiPost('/api/swarm/dialogue/action', { action: 'sweep', force: false });
        await refreshAll(false);
        setNotice('ok', `Sweep complete: processed=${r.processed || 0}, closed_idle=${(r.closed_idle || []).length}`);
      } catch (e) { setNotice('err', e.message); }
    }));
    qBar.appendChild(btn('TRIGGER CHECK-IN (IF NEW)', 'fab-btn-sm', async () => {
      try {
        const r = await apiPost('/api/swarm/dialogue/action', { action: 'checkin', peer: 'auto', force: false });
        await refreshAll(false);
        setNotice('ok', r.skipped ? `Check-in skipped (${r.reason})` : `Check-in sent to ${r.peer} (${r.thread_id})`);
      } catch (e) { setNotice('err', e.message); }
    }));
    qBar.appendChild(btn('FORCE CHECK-IN', 'fab-btn-sm', async () => {
      try {
        const r = await apiPost('/api/swarm/dialogue/action', { action: 'checkin', peer: 'auto', force: true });
        await refreshAll(false);
        setNotice('ok', r.skipped ? `Check-in skipped (${r.reason})` : `Forced check-in sent to ${r.peer} (${r.thread_id})`);
      } catch (e) { setNotice('err', e.message); }
    }));
    cfgCard.appendChild(qBar);

    if (state.showDialogueConfig) {
      const fGrid = el('div', 'fab-form-grid');
      const iSweep = textInput('fabDlgSweep', cfg.sweep_interval_sec, '600', 'number');
      const iDeb = textInput('fabDlgDeb', cfg.wake_debounce_sec, '25', 'number');
      const iCool = textInput('fabDlgCool', cfg.wake_cooldown_sec, '90', 'number');
      const iChk = textInput('fabDlgChk', cfg.checkin_interval_sec, '28800', 'number');
      const iMaxM = textInput('fabDlgMaxM', cfg.max_thread_messages, '10', 'number');
      const iMaxT = textInput('fabDlgMaxT', cfg.max_react_turns_per_reply, '30', 'number');
      const iTout = textInput('fabDlgTout', cfg.reply_timeout_sec, '420', 'number');
      const iBudg = textInput('fabDlgBudg', cfg.daily_turn_budget, '24', 'number');
      const iPrio = textInput('fabDlgPrio', cfg.lease_priority, '30', 'number');
      const iNov = textInput('fabDlgNov', cfg.novelty_overlap_cutoff, '0.72', 'number');
      iNov.step = '0.02';
      const iGrace = textInput('fabDlgGrace', cfg.delegate_sync_grace_sec, '15', 'number');
      const iAwait = textInput('fabDlgAwait', cfg.delegate_await_timeout_sec, '600', 'number');
      const iDis = textInput(
        'fabDlgDis',
        Array.isArray(cfg.disabled_tools) ? cfg.disabled_tools.join(', ') : '',
        'e.g. bash_exec, +crypto, +git (empty = full trust)'
      );

      fGrid.appendChild(field('Sweep Interval (60-7200s)', iSweep));
      fGrid.appendChild(field('Wake Debounce (5-120s)', iDeb));
      fGrid.appendChild(field('Peer Cooldown (15-600s)', iCool));
      fGrid.appendChild(field('Check-In Interval (0 or 3600-86400s)', iChk));
      fGrid.appendChild(field('Max Thread Messages (2-32)', iMaxM));
      fGrid.appendChild(field('Max ReAct Turns / Reply (5-200)', iMaxT));
      fGrid.appendChild(field('Reply Timeout (60-1800s)', iTout));
      fGrid.appendChild(field('Daily Turn Budget (0-200)', iBudg));
      fGrid.appendChild(field('FIFO Lease Priority (10-60)', iPrio));
      fGrid.appendChild(field('Novelty Overlap Cutoff (0.40-0.95)', iNov));
      fGrid.appendChild(field('Delegate Sync Grace (0-60s)', iGrace));
      fGrid.appendChild(field('Delegate Await Timeout (60-3600s)', iAwait));
      fGrid.appendChild(field('Disabled Tools / +Bundles', iDis));
      cfgCard.appendChild(fGrid);

      const tRow = el('div', 'fab-toolbar');
      const chkMemApp = document.createElement('input');
      chkMemApp.type = 'checkbox';
      chkMemApp.checked = !!cfg.require_memory_approval;
      const lblMem = el('label', 'fab-check');
      lblMem.appendChild(chkMemApp);
      lblMem.appendChild(el('span', '', 'Require 1-Click Approval Before Sleep Memory Promotion'));
      tRow.appendChild(lblMem);

      const chkDisc = document.createElement('input');
      chkDisc.type = 'checkbox';
      chkDisc.checked = cfg.discord_summary_on_master_close !== false;
      const lblDisc = el('label', 'fab-check');
      lblDisc.appendChild(chkDisc);
      lblDisc.appendChild(el('span', '', 'Master (#1) Discord Summary on Multi-Turn Close'));
      tRow.appendChild(lblDisc);
      cfgCard.appendChild(tRow);

      const sRow = el('div', 'fab-toolbar');
      sRow.appendChild(btn('SAVE DIALOGUE CONFIG', 'fab-btn-sm fab-btn-ok', async () => {
        try {
          const disabledList = iDis.value.split(',').map((s) => s.trim()).filter(Boolean);
          const r = await apiPost('/api/swarm/dialogue/config', {
            sweep_interval_sec: parseInt(iSweep.value, 10),
            wake_debounce_sec: parseInt(iDeb.value, 10),
            wake_cooldown_sec: parseInt(iCool.value, 10),
            checkin_interval_sec: parseInt(iChk.value, 10),
            max_thread_messages: parseInt(iMaxM.value, 10),
            max_react_turns_per_reply: parseInt(iMaxT.value, 10),
            reply_timeout_sec: parseInt(iTout.value, 10),
            daily_turn_budget: parseInt(iBudg.value, 10),
            lease_priority: parseInt(iPrio.value, 10),
            novelty_overlap_cutoff: parseFloat(iNov.value),
            delegate_sync_grace_sec: parseInt(iGrace.value, 10),
            delegate_await_timeout_sec: parseInt(iAwait.value, 10),
            disabled_tools: disabledList,
            require_memory_approval: chkMemApp.checked,
            discord_summary_on_master_close: chkDisc.checked,
          });
          if (r.config) state.dialogueConfig = r.config;
          setNotice('ok', 'Saved swarm dialogue hyperparameters to dialogue_config.json');
        } catch (e) { setNotice('err', e.message); }
      }));
      sRow.appendChild(twoClickConfirm('dlg-reset', 'RESET DEFAULTS', 'CONFIRM RESET?', 'fab-btn-sm fab-btn-danger', async () => {
        try {
          const r = await apiPost('/api/swarm/dialogue/config', { reset: true });
          if (r.config) state.dialogueConfig = r.config;
          setNotice('ok', 'Reset all swarm dialogue hyperparameters to v2.4 defaults');
        } catch (e) { setNotice('err', e.message); }
      }));
      cfgCard.appendChild(sRow);
    }
    root.appendChild(cfgCard);

    // 2. Constructive Peer Dialogue Composer
    const compCard = el('div', 'fab-card');
    compCard.appendChild(el('div', 'fab-card-title', 'START CONSTRUCTIVE PEER DIALOGUE'));
    const cGrid = el('div', 'fab-form-grid');
    const peerOpts = peers.map((p) => ({ value: p, label: `Direct -> ${p}` })).concat([{ value: '', label: '(Broadcast to Ring)' }]);
    const cPeer = bindDraft(selectInput('fabDlgPeer', peerOpts, peers[0] || ''), 'dlgPeer', peers[0] || '');
    const tplNames = Object.keys(tpls);
    const tplOpts = [{ value: '', label: '(Custom — no template)' }].concat(
      tplNames.map((k) => ({ value: k, label: `${k} (${(tpls[k] && tpls[k].intent) || 'msg'})` }))
    );
    const cTpl = bindDraft(selectInput('fabDlgTpl', tplOpts, ''), 'dlgTpl', '');
    const cUrg = bindDraft(selectInput('fabDlgUrg', [
      { value: 'wake', label: 'wake (debounced reply)' },
      { value: 'batch', label: 'batch (next idle sweep)' },
      { value: 'passive', label: 'passive (archive only)' },
    ], 'wake'), 'dlgUrg', 'wake');
    const cMax = bindDraft(textInput('fabDlgMax', String(cfg.max_thread_messages || 10), '10', 'number'), 'dlgMax', String(cfg.max_thread_messages || 10));
    const cTag = bindDraft(textInput('fabDlgTag', '', 'e.g. architecture, research, peer_review'), 'dlgTag', '');
    const cRefs = bindDraft(textInput('fabDlgRefs', '', 'Optional anchors: commit:ccb266a, lib/core/react.sh'), 'dlgRefs', '');

    cGrid.appendChild(field('Target Peer', cPeer));
    cGrid.appendChild(field('Constructive Template', cTpl));
    cGrid.appendChild(field('Canonical Urgency', cUrg));
    cGrid.appendChild(field('Max Messages (2-32)', cMax));
    cGrid.appendChild(field('Topic Tag', cTag));
    cGrid.appendChild(field('Context Refs (comma-separated)', cRefs));
    compCard.appendChild(cGrid);

    const cMsg = bindDraft(textArea('fabDlgMsg', '', 'Ask a grounded, tool-verifiable question or open a structured debate with your peer lodge...'), 'dlgMsg', '');
    compCard.appendChild(field('Message', cMsg));

    const cActs = el('div', 'fab-toolbar');
    cActs.appendChild(btn('SEND SIGNED DIALOGUE', 'fab-btn-sm fab-btn-ok', async () => {
      const txt = cMsg.value.trim();
      if (!txt) { setNotice('err', 'Enter a dialogue message first'); return; }
      try {
        const refsArr = cRefs.value.split(',').map((s) => s.trim()).filter(Boolean);
        const r = await apiPost('/api/swarm/dialogue/send', {
          to: cPeer.value || undefined,
          template: cTpl.value || undefined,
          urgency: cUrg.value,
          max_thread_messages: parseInt(cMax.value, 10) || undefined,
          topic_tag: cTag.value.trim() || undefined,
          context_refs: refsArr,
          message: txt,
        });
        state.drafts.dlgMsg = '';
        await refreshAll(false);
        setNotice('ok', `Sent dialogue ${r.thread_id || ''} (urgency=${r.urgency}, max=${r.max_thread_messages})`);
      } catch (e) { setNotice('err', e.message); }
    }));
    compCard.appendChild(cActs);
    root.appendChild(compCard);

    // 3. Live Swarm Dialogue Feed (Pure DOM)
    const feedCard = el('div', 'fab-card');
    const fHead = el('div', 'fab-card-head');
    const pendingMemCount = threads.filter((t) => t.memory_pending_approval).length;
    fHead.appendChild(el('div', 'fab-card-title', `SWARM DIALOGUE FEED (${threads.length} THREADS)`));
    if (pendingMemCount > 0) {
      fHead.appendChild(chip(`${pendingMemCount} SLEEP MEMORY PENDING APPROVAL`, 'warn'));
    }
    feedCard.appendChild(fHead);

    if (!threads.length) {
      feedCard.appendChild(el('div', 'fab-muted', 'No autonomous swarm dialogue threads recorded yet.'));
    } else {
      const list = el('div', 'fab-dlg-list');
      threads.forEach((t) => {
        const tid = t.thread_id || '';
        const item = el('div', 'fab-dlg-item' + (t.status === 'muted' ? ' muted' : ''));
        const top = el('div', 'fab-card-head');
        top.appendChild(el('div', 'fab-mono', `${tid} · peer=${t.peer || '?'} · ring=${t.ring_id || '-'}`));
        const tags = el('div', 'fab-row');
        const stKind = t.status === 'open' ? 'ok' : t.status === 'muted' ? 'warn' : 'muted';
        tags.appendChild(chip(String(t.status || 'open').toUpperCase(), stKind));
        tags.appendChild(chip(`${t.turn_count || 0}/${t.max_thread_messages || 10} TURNS`, 'accent'));
        if (t.topic_tag) tags.appendChild(chip(t.topic_tag, 'muted'));
        if (t.is_curiosity) tags.appendChild(chip('CURIOSITY', 'accent'));
        if (t.scene_id) tags.appendChild(chip(`SCENE #${t.scene_id}`, 'ok'));
        if (t.lora_trace_exported) tags.appendChild(chip('LORA TRACE', 'accent'));
        if (t.memory_promoted) tags.appendChild(chip('SLEEP MEMORY PROMOTED', 'ok'));
        else if (t.memory_pending_approval) tags.appendChild(chip('MEMORY PENDING APPROVAL', 'warn'));
        else if (t.consolidated) tags.appendChild(chip('JOURNAL ONLY', 'muted'));
        if (t.discord_summarized) tags.appendChild(chip('DISCORD SUMMARY', 'accent'));
        top.appendChild(tags);
        item.appendChild(top);

        item.appendChild(el('div', 'fab-dlg-preview', t.last_preview || '(no preview)'));
        const metaLine = [
          `last=${t.last_sender || '?'} (${t.last_intent || 'msg'})`,
          `updated=${fmtEpochShort(t.updated_at)}`,
        ];
        if (Array.isArray(t.anchors) && t.anchors.length) {
          metaLine.push(`anchors=${t.anchors.slice(0, 3).join(', ')}`);
        }
        item.appendChild(el('div', 'fab-muted', metaLine.join(' · ')));

        const acts = el('div', 'fab-toolbar');
        const isExpanded = state.expandedThreadId === tid;
        acts.appendChild(btn(isExpanded ? 'HIDE TRANSCRIPT ▴' : 'VIEW TRANSCRIPT ▾', 'fab-btn-sm', async () => {
          if (isExpanded) {
            state.expandedThreadId = null;
            state.expandedTurns = [];
            render();
            return;
          }
          try {
            const det = await apiGet(`/api/swarm/dialogue/threads/${encodeURIComponent(tid)}`);
            state.expandedThreadId = tid;
            state.expandedTurns = Array.isArray(det.turns) ? det.turns : [];
            render();
          } catch (e) { setNotice('err', e.message); }
        }));
        if (t.status === 'open') {
          acts.appendChild(btn('CLOSE & CONSOLIDATE', 'fab-btn-sm', async () => {
            try {
              await apiPost('/api/swarm/dialogue/action', { action: 'close', thread_id: tid });
              await refreshAll(false);
              setNotice('ok', `Closed and consolidated thread ${tid}`);
            } catch (e) { setNotice('err', e.message); }
          }));
        }
        if (t.status !== 'muted') {
          acts.appendChild(btn('MUTE', 'fab-btn-sm fab-btn-danger', async () => {
            try {
              await apiPost('/api/swarm/dialogue/action', { action: 'mute', thread_id: tid });
              await refreshAll(false);
              setNotice('ok', `Muted thread ${tid}`);
            } catch (e) { setNotice('err', e.message); }
          }));
        }
        if (t.memory_pending_approval) {
          acts.appendChild(btn('APPROVE FOR SLEEP MEMORY', 'fab-btn-sm fab-btn-ok', async () => {
            try {
              const r = await apiPost('/api/swarm/dialogue/action', { action: 'approve_memory', thread_id: tid });
              await refreshAll(false);
              setNotice('ok', `Promoted ${tid} to Sleep memory (${r.memory_path || '.george/memories/'})`);
            } catch (e) { setNotice('err', e.message); }
          }));
        }
        item.appendChild(acts);

        if (isExpanded) {
          const trBox = el('div', 'fab-dlg-transcript');
          if (!state.expandedTurns.length) {
            trBox.appendChild(el('div', 'fab-muted', 'No turns stored in forensic archive.'));
          } else {
            state.expandedTurns.forEach((turn) => {
              const row = el('div', 'fab-dlg-turn');
              const tHead = el('div', 'fab-row');
              tHead.appendChild(chip(`T${turn.turn_index || '?'}`, 'accent'));
              tHead.appendChild(el('strong', 'fab-mono', turn.sender || '?'));
              tHead.appendChild(chip(turn.intent || 'msg', turn.intent === 'closure' ? 'ok' : 'muted'));
              tHead.appendChild(chip(turn.urgency || 'passive', 'muted'));
              tHead.appendChild(el('span', 'fab-muted', fmtEpochShort(turn.ts)));
              row.appendChild(tHead);
              const bodyPre = el('pre', 'fab-dlg-msg', turn.message || '');
              row.appendChild(bodyPre);
              trBox.appendChild(row);
            });
          }
          item.appendChild(trBox);
        }
        list.appendChild(item);
      });
      feedCard.appendChild(list);
    }
    root.appendChild(feedCard);
  }

  // ── Root Render ───────────────────────────────────────────────────────────

  function render() {
    const mount = document.getElementById('fabricConsole');
    if (!mount) return;
    clear(mount);

    const header = el('div', 'fab-header');
    header.appendChild(el('div', 'fab-title', 'FABRIC & SOVEREIGN SWARM CONSOLE'));
    header.appendChild(btn('↻ REFRESH', 'fab-btn-sm', () => refreshAll(false)));
    mount.appendChild(header);

    const tabBar = el('div', 'fab-tabs');
    const pendingCount = (((state.swarm || {}).recruits || {}).pending || []).length;
    const dlgPendingMem = (state.dialogueThreads || []).filter((t) => t.memory_pending_approval).length;
    const dlgOpenCount = (state.dialogueThreads || []).filter((t) => t.status === 'open').length;
    const dlgBadge = dlgPendingMem > 0 ? ` (${dlgPendingMem}!)` : (dlgOpenCount > 0 ? ` (${dlgOpenCount})` : '');
    [
      ['topology', pendingCount > 0 ? `1 · TOPOLOGY & SWARM (${pendingCount})` : '1 · TOPOLOGY & SWARM'],
      ['wizard', '2 · ENDPOINT WIZARD'],
      ['router', '3 · ROUTER & LAB'],
      ['fifo', '4 · FIFO & PEERS'],
      ['dialogue', `5 · DIALOGUE & FEED${dlgBadge}`],
    ].forEach(([tid, label]) => {
      const b = el('button', 'fab-tab' + (activeTab === tid ? ' active' : ''), label);
      b.type = 'button';
      b.addEventListener('click', () => { activeTab = tid; render(); });
      tabBar.appendChild(b);
    });
    mount.appendChild(tabBar);

    if (state.notice) {
      const n = el('div', 'fab-notice fab-notice-' + state.notice.kind, state.notice.text);
      mount.appendChild(n);
    }

    const body = el('div', 'fab-body');
    if (activeTab === 'topology') renderTopologyTab(body);
    else if (activeTab === 'wizard') renderWizardTab(body);
    else if (activeTab === 'router') renderRouterTab(body);
    else if (activeTab === 'dialogue') renderDialogueTab(body);
    else renderFifoTab(body);
    mount.appendChild(body);
  }

  function init() {
    const mount = document.getElementById('fabricConsole');
    if (!mount) return;
    render();
    refreshAll(true);
    setInterval(() => {
      const pane = mount.closest('.drawer-pane');
      if (!pane || pane.classList.contains('active')) {
        refreshAll(true);
      }
    }, 10000);
  }

  window.LodgeFabric = {
    refresh: () => refreshAll(false),
    openTab: (tab) => { activeTab = tab; render(); refreshAll(true); },
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
