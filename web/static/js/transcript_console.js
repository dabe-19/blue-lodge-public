// ============================================================================
// BLUE LODGE // Structured Active Transcript, CoT, Tool Diff & Markdown Console
// Coalesces streamed token chunks and archived markdown transcripts into clean
// semantic cards (Turn, Thought, Tool Call w/ Diffs, Observation, Rich Markdown
// Output, Honeydew Checklist, System). Strictly XSS-safe pure DOM (zero innerHTML).
// ============================================================================
(function () {
  'use strict';

  const ANSI_RE = /\x1b\[[0-9;?]*[a-zA-Z]/g;
  const ANSI_RESET_RE = /\x1b\[(?:0)?m/;

  function stripAnsi(s) {
    return String(s || '').replace(ANSI_RE, '').replace(/\r/g, '');
  }

  function el(tag, opts, children) {
    const node = document.createElement(tag);
    if (opts) {
      if (opts.className) node.className = opts.className;
      if (opts.text != null) node.textContent = String(opts.text);
      if (opts.title) node.title = opts.title;
      if (opts.value != null) node.value = String(opts.value);
      if (opts.attrs) {
        Object.entries(opts.attrs).forEach(([k, v]) => node.setAttribute(k, String(v)));
      }
      if (opts.on) {
        Object.entries(opts.on).forEach(([ev, fn]) => node.addEventListener(ev, fn));
      }
    }
    (children || []).forEach((c) => {
      if (c != null) node.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
    });
    return node;
  }

  function getSpeedMode() {
    const saved = localStorage.getItem('george-pacing');
    if (saved === '0' || saved === 'instant') return 'instant';
    if (saved === '30' || saved === 'reading') return 'reading';
    if (saved === '60' || saved === 'smooth') return 'smooth';
    return 'instant';
  }

  function setSpeedMode(mode) {
    const map = { instant: '0', smooth: '60', reading: '30' };
    localStorage.setItem('george-pacing', map[mode] || '0');
    const specSel = document.getElementById('gaugePacingSelect');
    if (specSel && map[mode]) specSel.value = map[mode];
  }

  function formatCharCount(n) {
    if (n >= 1000) return `${(n / 1000).toFixed(1)}k ch`;
    return `${n} ch`;
  }

  function prettyTryJson(text) {
    const t = String(text || '').trim();
    if ((t.startsWith('{') && t.endsWith('}')) || (t.startsWith('[') && t.endsWith(']'))) {
      try {
        return JSON.stringify(JSON.parse(t), null, 2);
      } catch (_) {}
    }
    return text;
  }

  function safeParseJson(text) {
    const t = String(text || '').trim();
    if (!t) return null;
    const start = t.indexOf('{');
    const end = t.lastIndexOf('}');
    if (start === -1 || end <= start) return null;
    try {
      const obj = JSON.parse(t.slice(start, end + 1));
      return obj && typeof obj === 'object' ? obj : null;
    } catch (_) {
      return null;
    }
  }

  // Split lines that accidentally fuse thought/prose text with an inline tool/obs marker
  function splitInlineTransitions(rawLine) {
    const s = String(rawLine || '');
    if (!s) return [''];
    const markers = [
      /(?=\s+▸\s*(?:Native Tool Call:|Adaptive Barrier|Barrier:))/g,
      /(?=\s+\[DEBUG:\s*Tool Args\])/g,
      /(?=\s+✓\s*Observation received from\b)/g,
    ];
    let parts = [s];
    for (const rx of markers) {
      const next = [];
      for (const p of parts) {
        const split = p.split(rx);
        for (const sp of split) {
          if (sp.length > 0) next.push(sp);
        }
      }
      parts = next;
    }
    return parts.length ? parts : [''];
  }

  // Returns true if a trimmed line is an unmistakable non-thought structural boundary
  function isBoundaryOutOfThought(t) {
    return (
      /^(?:──+|───+|#{2,3})\s*Turn\b/i.test(t) ||
      /^Turn\s+\d+\/\d+/.test(t) ||
      /^▸\s*(?:Native Tool Call:|Adaptive Barrier|Barrier:)/i.test(t) ||
      /^(?:Tool Call:|Action:|Calling tool:|<tool_call>|Native Tool Call:)/i.test(t) ||
      /^\[DEBUG:\s*(?:Tool Args|Observation)/i.test(t) ||
      /^(?:Observation:|↳\s*Digest:|Tool output:)/i.test(t) ||
      /^[✓✗]\s+/.test(t) ||
      /^\[(?:TOOL_START|TOOL_OK|TOOL_FAIL|TOOL_PROG|ERROR|SUCCESS|CRITICAL OPERATOR DIRECTIVE|OPERATOR GUIDANCE INJECTION|Steer Injected|COMPACT INTERRUPT|CIRCUIT BREAKER|GUARD NOTICE|REMEDIATION_COMPLETE|evaluator|digest|honeydew|tool-mask|debug|info|MCP|FIFO_IPC|FIFO_GC|EMIT|REACTION|CHECKPOINT|REMEDIATION|lease)\b/i.test(t) ||
      /^`?\d{2}:\d{2}:\d{2}`?\s*\*\*(?:step|tool_call|ok|err|error|dim|info|warn|thought|Honeydew|prompt-injection)[^*]*:\*\*/i.test(t) ||
      /^<\/?details>/i.test(t) ||
      /^<summary>/i.test(t) ||
      /^---+$/.test(t) ||
      /^#{1,3}\s+Honeydew Execution Plan/i.test(t)
    );
  }

  // Classify a single clean line into a semantic block kind using stateful transitions
  function classifySegment(rawLine, st) {
    const hasAnsiReset = ANSI_RESET_RE.test(rawLine);
    const clean = stripAnsi(rawLine);
    const t = clean.trim();

    // Standalone ANSI reset line emitted by react.sh at the end of a streamed [thought] block
    if (!t) {
      if (hasAnsiReset && st.inThought) {
        st.inThought = false;
        st.activeKind = null;
        return { kind: 'noop', text: '', cont: false };
      }
      if (st.inDetails) return { kind: 'noop', text: '', cont: false };
      return { kind: st.activeKind || 'prose', text: '\n', cont: true };
    }

    // Saved markdown transcript <details> blocks (Tool Execution archives)
    if (/^<details>$/i.test(t)) {
      st.inThought = false;
      st.inThoughtFence = false;
      st.inDetails = true;
      st.detailsMode = 'header';
      st.inObs = false;
      st.activeKind = null;
      return { kind: 'noop', text: '', cont: false };
    }
    if (/^<\/details>$/i.test(t)) {
      st.inDetails = false;
      st.detailsMode = '';
      st.inDetailsFence = false;
      st.inObs = false;
      st.activeKind = null;
      return { kind: 'noop', text: '', cont: false };
    }
    if (st.inDetails) {
      if (/^<summary>/i.test(t)) {
        const plain = t.replace(/<[^>]+>/g, '').replace(/`/g, '').trim();
        st.detailsToolName = (plain.match(/Tool Execution:\s*([a-zA-Z0-9_.:-]+)/i) || [])[1] || 'tool';
        st.activeKind = 'observation';
        st.inObs = true;
        return { kind: 'observation', text: plain, cont: false };
      }
      if (/^\*\*Call ID:\*\*/i.test(t)) {
        return { kind: 'noop', text: '', cont: false };
      }
      if (/^\*\*Arguments:\*\*/i.test(t)) {
        st.detailsMode = 'args';
        st.activeKind = 'tool';
        return { kind: 'tool', text: `Native Tool Call: ${st.detailsToolName || 'tool'}`, cont: false };
      }
      if (/^\*\*Observation:\*\*/i.test(t)) {
        st.detailsMode = 'obs';
        st.activeKind = 'observation';
        st.inObs = true;
        return { kind: 'observation', text: `[DEBUG: Observation (${st.detailsToolName || 'tool'})]`, cont: false };
      }
      if (/^```/.test(t)) {
        st.inDetailsFence = !st.inDetailsFence;
        return { kind: 'noop', text: '', cont: false };
      }
      if (st.detailsMode === 'args') {
        return { kind: 'tool', text: `[DEBUG: Tool Args] ${t}`, cont: true };
      }
      if (st.detailsMode === 'obs') {
        return { kind: 'observation', text: clean, cont: true };
      }
      return { kind: 'noop', text: '', cont: false };
    }

    // Markdown horizontal rules in saved transcripts
    if (/^---+$/.test(t)) {
      st.inThought = false;
      st.inThoughtFence = false;
      st.inObs = false;
      st.activeKind = null;
      return { kind: 'noop', text: '', cont: false };
    }

    // Saved transcript header / metadata lines
    if (
      /^#\s+Task Transcript$/i.test(t) ||
      /^\*\*(?:Started|Ended|Duration|Directory|Model|Backend|Prompts Log|Main Transcript):\*\*/i.test(t)
    ) {
      st.inThought = false;
      st.inObs = false;
      const cont = st.activeKind === 'system';
      st.activeKind = 'system';
      return { kind: 'system', text: t.replace(/\*\*/g, ''), cont };
    }
    if (/^\*\*Task:\*\*/i.test(t)) {
      st.inThought = false;
      st.inObs = false;
      st.activeKind = null;
      return { kind: 'banner', text: t.replace(/^\*\*Task:\*\*\s*/i, 'PRIMARY OBJECTIVE: '), cont: false };
    }

    // Saved Honeydew Execution Plan block
    if (/^#{2,3}\s+Honeydew Execution Plan/i.test(t) || /^`?\d{2}:\d{2}:\d{2}`?\s*\*\*Honeydew Execution Plan[^*]*:\*\*/i.test(t)) {
      st.inThought = false;
      st.inObs = false;
      st.inHoneydew = true;
      st.activeKind = 'honeydew';
      const label = t.replace(/^#{2,3}\s+/, '').replace(/^`?\d{2}:\d{2}:\d{2}`?\s*\*\*/, '').replace(/\*\*:?\s*$/, '').trim();
      return { kind: 'honeydew', text: label, cont: false };
    }
    if (/^──\s*Honeydew Execution Plan/i.test(t)) {
      st.inThought = false;
      st.inObs = false;
      st.inHoneydew = true;
      st.activeKind = 'honeydew';
      return { kind: 'honeydew', text: 'Honeydew Execution Plan', cont: false };
    }
    if (st.inHoneydew) {
      if (/^```/.test(t)) {
        st.inHoneydewFence = !st.inHoneydewFence;
        if (!st.inHoneydewFence) {
          st.inHoneydew = false;
          st.activeKind = null;
        }
        return { kind: 'noop', text: '', cont: false };
      }
      if (/^\[[ ✓xX]\]\s+Step\s+\d+:/i.test(t)) {
        return { kind: 'honeydew', text: t, cont: true };
      }
      if (!st.inHoneydewFence) {
        st.inHoneydew = false;
        st.activeKind = null;
      } else {
        return { kind: 'honeydew', text: clean, cont: true };
      }
    }

    // Turn markers
    if (/^(?:──+|───+|#{2,3})\s*Turn\b/i.test(t) || /^Turn\s+\d+\/\d+/.test(t)) {
      st.inThought = false;
      st.inThoughtFence = false;
      st.inObs = false;
      st.activeKind = null;
      return { kind: 'turn', text: t, cont: false };
    }

    // Explicit CoT start
    if (
      t.startsWith('<think>') ||
      t.startsWith('[thought]') ||
      t.startsWith('Thought:') ||
      /^`?\d{2}:\d{2}:\d{2}`?\s*\*\*thought:\*\*/i.test(t) ||
      t.startsWith('**thought:**')
    ) {
      const closedOnSameLine = t.includes('</think>') || t.includes('[/thought]') || (hasAnsiReset && t.startsWith('[thought]'));
      st.inThought = !closedOnSameLine;
      st.inThoughtFence = false;
      st.inObs = false;
      const body = t
        .replace(/^<think>\s*/i, '')
        .replace(/<\/think>\s*$/i, '')
        .replace(/^\[thought\]\s*/i, '')
        .replace(/\[\/thought\]\s*$/i, '')
        .replace(/^Thought:\s*/i, '')
        .replace(/^`?\d{2}:\d{2}:\d{2}`?\s*\*\*thought:\*\*\s*/i, '')
        .replace(/^\*\*thought:\*\*\s*/i, '');
      const startsNew = st.activeKind !== 'thought';
      st.activeKind = closedOnSameLine ? null : 'thought';
      return { kind: 'thought', text: body, cont: !startsNew };
    }

    // Inside CoT block — strictly watch for ANY structural boundary or ANSI reset!
    if (st.inThought) {
      if (t === '```') {
        if (!st.inThoughtFence && (!st.currentThoughtHasBody)) {
          st.inThoughtFence = true;
          return { kind: 'noop', text: '', cont: false };
        }
        if (st.inThoughtFence) {
          st.inThoughtFence = false;
          st.inThought = false;
          st.activeKind = null;
          return { kind: 'noop', text: '', cont: false };
        }
      }
      if (isBoundaryOutOfThought(t)) {
        st.inThought = false;
        st.inThoughtFence = false;
        st.activeKind = null;
        return classifySegment(rawLine, st);
      }
      if (t.includes('</think>') || t.includes('[/thought]')) {
        st.inThought = false;
        st.inThoughtFence = false;
        const cleaned = t.replace(/<\/think>/gi, '').replace(/\[\/thought\]/gi, '').trim();
        st.activeKind = null;
        if (!cleaned) return { kind: 'noop', text: '', cont: false };
        return { kind: 'thought', text: cleaned, cont: true };
      }
      if (hasAnsiReset) {
        st.inThought = false;
        st.activeKind = null;
        return { kind: 'thought', text: clean, cont: true };
      }
      st.currentThoughtHasBody = true;
      return { kind: 'thought', text: clean, cont: true };
    }

    // Steering / Compaction / Circuit / Primary Objective banners
    if (
      t.includes('[CRITICAL OPERATOR DIRECTIVE') ||
      t.includes('[OPERATOR GUIDANCE INJECTION]') ||
      t.includes('[Steer Injected]') ||
      t.includes('[COMPACT INTERRUPT]') ||
      t.includes('[CIRCUIT BREAKER]') ||
      t.includes('[GUARD NOTICE]') ||
      t.startsWith('PRIMARY OBJECTIVE:')
    ) {
      st.inObs = false;
      st.activeKind = null;
      return { kind: 'banner', text: t, cont: false };
    }

    // Tool call dispatch (including ▸ Native Tool Call:, Adaptive Barrier, [DEBUG: Tool Args], markdown **step:**/**tool_call:**)
    if (
      /^▸\s*Native Tool Call:/i.test(t) ||
      t.startsWith('Tool Call:') ||
      t.startsWith('Action:') ||
      t.startsWith('Calling tool:') ||
      t.startsWith('<tool_call>') ||
      t.includes('Native Tool Call:') ||
      t.includes('[TOOL_START]') ||
      t.includes('[DEBUG: Tool Args]') ||
      /^`?\d{2}:\d{2}:\d{2}`?\s*\*\*(?:step|tool_call):\*\*/i.test(t)
    ) {
      st.inObs = false;
      const isArgsCont =
        (t.includes('[DEBUG: Tool Args]') ||
          t.startsWith('{') ||
          /^`?\d{2}:\d{2}:\d{2}`?\s*\*\*tool_call:\*\*/i.test(t)) &&
        st.activeKind === 'tool';
      st.activeKind = 'tool';
      return { kind: 'tool', text: t, cont: isArgsCont };
    }

    // Adaptive Barrier status lines -> compact system events
    if (/^▸\s*(?:Adaptive Barrier|Barrier:)/i.test(t)) {
      st.inObs = false;
      const cont = st.activeKind === 'system';
      st.activeKind = 'system';
      return { kind: 'system', text: t, cont };
    }

    // Observations / tool results (including ✓ Observation received from ...)
    if (
      /^✓\s*Observation received from\b/i.test(t) ||
      /^`?\d{2}:\d{2}:\d{2}`?\s*\*\*ok:\*\*\s*Observation received/i.test(t) ||
      t.startsWith('Observation:') ||
      t.startsWith('[DEBUG: Observation') ||
      t.startsWith('↳ Digest:') ||
      t.startsWith('Tool output:') ||
      t.includes('[TOOL_OK]') ||
      t.includes('[TOOL_FAIL]') ||
      t.includes('[TOOL_PROG]') ||
      t.startsWith('**observation')
    ) {
      const startsFreshObs =
        /^✓\s*Observation received from\b/i.test(t) ||
        /^`?\d{2}:\d{2}:\d{2}`?\s*\*\*ok:\*\*\s*Observation received/i.test(t) ||
        t.startsWith('Observation:') ||
        t.includes('[TOOL_OK]') ||
        t.includes('[TOOL_FAIL]');
      const cont = st.inObs && st.activeKind === 'observation' && !startsFreshObs;
      st.inObs = true;
      st.activeKind = 'observation';
      return { kind: 'observation', text: clean, cont };
    }

    // Errors / Success
    if (
      t.startsWith('✗') ||
      t.startsWith('[ERROR]') ||
      t.startsWith('ERROR:') ||
      t.startsWith('Traceback (most recent') ||
      /^`?\d{2}:\d{2}:\d{2}`?\s*\*\*err(?:or)?:\*\*/i.test(t)
    ) {
      st.inObs = false;
      st.activeKind = null;
      return { kind: 'error', text: t, cont: false };
    }
    if (
      t.startsWith('✓') ||
      t.startsWith('[SUCCESS]') ||
      t.includes('✓ Task Complete') ||
      t === '[REMEDIATION_COMPLETE]' ||
      /^`?\d{2}:\d{2}:\d{2}`?\s*\*\*ok:\*\*/i.test(t)
    ) {
      st.inObs = false;
      st.activeKind = null;
      return { kind: 'success', text: t, cont: false };
    }

    // System metadata lines
    if (
      /^\[(?:evaluator|digest|honeydew|tool-mask|debug|info|MCP|FIFO_IPC|FIFO_GC|EMIT|REACTION|CHECKPOINT|REMEDIATION|lease)/i.test(t) ||
      /^(?:Context Window:|Active Engine:|Task Profile:|Execution Plan|Assembling context|Starting Task:|●\s*Starting Task:|Transcript:|\*\*(?:Task|Started|Directory|Model|Backend|dim):\*\*)/i.test(t) ||
      /^`?\d{2}:\d{2}:\d{2}`?\s*\*\*(?:dim|info|warn):\*\*/i.test(t)
    ) {
      st.inObs = false;
      const cont = st.activeKind === 'system';
      st.activeKind = 'system';
      return { kind: 'system', text: t, cont };
    }

    if (st.inObs) {
      // Exit observation if clear markdown output heading starts (e.g. "## The Defect")
      if (/^#{1,3}\s+[A-Z]/.test(t) && !/^\d+:\s/.test(t)) {
        st.inObs = false;
        st.activeKind = 'prose';
        return { kind: 'prose', text: clean, cont: false };
      }
      return { kind: 'observation', text: clean, cont: true };
    }

    // Default: continuous model prose
    const cont = st.activeKind === 'prose';
    st.activeKind = 'prose';
    return { kind: 'prose', text: clean, cont };
  }

  function extractToolLabel(text) {
    const m =
      text.match(/(?:Native Tool Call:|Tool Call:|Calling tool:|\[TOOL_START\]|Action:|\*\*tool_call:\*\*|\*\*step:\*\*\s*Native Tool Call:)\s*([a-zA-Z0-9_.:-]+)/i) ||
      text.match(/"name"\s*:\s*"([^"]+)"/);
    return m ? m[1] : 'tool';
  }

  // ── Table & Structured Block Detectors ──────────────────────────────────────
  function isDashedColumnRule(line) {
    // Matches fixed-width CLI table dividers like: "----  ------  ----" or "=== ==="
    const t = String(line || '').trim();
    return /^[-=]{3,}(?:\s+[-=]{3,})+$/.test(t);
  }

  function parseFixedWidthColumns(ruleLine) {
    const cols = [];
    const rx = /[-=]{3,}/g;
    let m;
    while ((m = rx.exec(ruleLine)) !== null) {
      cols.push({ start: m.index, end: m.index + m[0].length });
    }
    return cols;
  }

  function sliceFixedWidthRow(line, cols) {
    const s = String(line || '');
    return cols.map((c, idx) => {
      const start = idx === 0 ? 0 : c.start;
      const end = idx === cols.length - 1 ? s.length : cols[idx + 1].start;
      return s.slice(start, end).trim();
    });
  }

  function isPipeSeparatorRow(line) {
    const t = String(line || '').trim();
    if (!t.includes('|') || !t.includes('-')) return false;
    return /^\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?$/.test(t);
  }

  // Split a GFM pipe table row while preserving escaped `\|` and pipes inside `code` spans
  function splitPipeTableRow(rowStr) {
    let s = String(rowStr || '').trim();
    if (s.startsWith('|')) s = s.slice(1);
    if (s.endsWith('|') && !s.endsWith('\\|')) s = s.slice(0, -1);
    const cells = [];
    let cur = '';
    let inTick = false;
    for (let i = 0; i < s.length; i++) {
      const ch = s[i];
      if (ch === '\\' && i + 1 < s.length && s[i + 1] === '|') {
        cur += '|';
        i++;
        continue;
      }
      if (ch === '`') {
        inTick = !inTick;
        cur += ch;
        continue;
      }
      if (ch === '|' && !inTick) {
        cells.push(cur.trim());
        cur = '';
        continue;
      }
      cur += ch;
    }
    cells.push(cur.trim());
    return cells;
  }

  function isTreeOrBoxLine(line) {
    return /[┌┐└┘├┤┬┴┼═║╔╗╚╝│]/.test(line) || /^\s*\+[-+]+\+\s*$/.test(line);
  }

  // ── Text Reflow (fixes random hard-wraps & mid-word splits in streamed thought/prose) ──
  function isMarkdownBlockStart(line) {
    const t = line.trim();
    if (!t) return true;
    return (
      /^#{1,6}\s/.test(t) ||
      /^[-*+•]\s+/.test(t) ||
      /^\d+[.)]\s+/.test(t) ||
      /^>\s?/.test(t) ||
      /^\|/.test(t) ||
      /^```/.test(t) ||
      /^<<<<<<<\s*SEARCH/i.test(t) ||
      /^=======\s*$/.test(t) ||
      /^>>>>>>>\s*REPLACE/i.test(t) ||
      /^={5,}/.test(t) ||
      /^---+$/.test(t) ||
      /^\[[ ✓xX]\]\s/.test(t) ||
      isDashedColumnRule(line) ||
      isPipeSeparatorRow(line) ||
      isTreeOrBoxLine(line)
    );
  }

  function reflowMarkdownText(raw) {
    const lines = String(raw || '').split('\n');
    const out = [];
    let inCode = false;
    let inEditBlock = false;
    let inFixedTable = false;

    for (let i = 0; i < lines.length; i++) {
      const ln = lines[i];
      const trimmed = ln.trim();
      const nextLn = i + 1 < lines.length ? lines[i + 1] : '';

      if (/^```/.test(trimmed)) {
        inCode = !inCode;
        inFixedTable = false;
        out.push(ln);
        continue;
      }
      if (inCode) {
        out.push(ln);
        continue;
      }
      if (/^<<<<<<<\s*SEARCH/i.test(trimmed)) {
        inEditBlock = true;
        inFixedTable = false;
        out.push(ln);
        continue;
      }
      if (inEditBlock) {
        out.push(ln);
        if (/^>>>>>>>\s*REPLACE/i.test(trimmed)) inEditBlock = false;
        continue;
      }
      if (!trimmed) {
        inFixedTable = false;
        if (out.length > 0 && out[out.length - 1] !== '') out.push('');
        continue;
      }
      // Preserve fixed-width dashed CLI tables (header + ---- ---- rule + data rows) verbatim!
      if (isDashedColumnRule(nextLn) || isDashedColumnRule(ln)) {
        inFixedTable = true;
        out.push(ln);
        continue;
      }
      if (inFixedTable) {
        if (/\s{2,}/.test(ln) || /^\S+\s+\S+/.test(trimmed)) {
          out.push(ln);
          continue;
        }
        inFixedTable = false;
      }
      // Preserve pipe tables (including tables without leading '|') and box/tree lines verbatim!
      if (
        (trimmed.includes('|') && (isPipeSeparatorRow(nextLn) || isPipeSeparatorRow(ln) || (out.length > 0 && out[out.length - 1].includes('|')))) ||
        isTreeOrBoxLine(ln)
      ) {
        out.push(ln);
        continue;
      }
      if (out.length === 0 || out[out.length - 1] === '' || isMarkdownBlockStart(ln)) {
        out.push(ln.replace(/\s{2,}/g, (m, off) => (off === 0 ? m : ' ')));
        continue;
      }
      const prev = out[out.length - 1];
      const prevT = prev.trim();
      // Do not merge into headings, tables, horizontal rules, trees, or lines ending with colon header
      if (
        /^#{1,6}\s/.test(prevT) ||
        /^\|/.test(prevT) ||
        /^---+$/.test(prevT) ||
        /^={5,}/.test(prevT) ||
        isTreeOrBoxLine(prev) ||
        isDashedColumnRule(prev) ||
        /:\s*$/.test(prevT)
      ) {
        out.push(ln.replace(/\s{2,}/g, (m, off) => (off === 0 ? m : ' ')));
        continue;
      }
      // Mid-word split repair (e.g. "journal" + "_written" or "foo" + ".py" or "func" + "()")
      const normTrimmed = trimmed.replace(/\s{2,}/g, ' ');
      if (/^[_\.,;:!?\)\]\}]/.test(normTrimmed) || (/[a-zA-Z0-9_]$/.test(prevT) && /^_[a-zA-Z0-9]/.test(normTrimmed))) {
        out[out.length - 1] = prev.replace(/\s+$/, '') + normTrimmed;
      } else if (prevT.endsWith('-') && !prevT.endsWith(' -') && !prevT.endsWith('--') && /^[a-z]/.test(normTrimmed)) {
        out[out.length - 1] = prev.replace(/\s+$/, '') + normTrimmed;
      } else {
        out[out.length - 1] = prev.replace(/\s+$/, '') + ' ' + normTrimmed;
      }
    }
    return out.join('\n').trim();
  }

  // ── Pure-DOM Inline Markdown Parser (zero innerHTML, 100% XSS-safe) ─────────
  function appendInlineMarkdown(parent, text) {
    const s = String(text || '');
    // Order: FTS5 >>>hit<<< mark, inline code, markdown link, bold+italic, bold, italic, bare URL
    const tokenRe = /(>>>([^<\n]+)<<<)|(`[^`\n]+`)|(\[([^\]]+)\]\((https?:\/\/[^\s)]+)\))|(\*\*\*([^*\n]+)\*\*\*)|(\*\*([^*\n]+)\*\*)|(\*([^*\n]+)\*)|(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"])/g;
    let lastIdx = 0;
    let m;
    while ((m = tokenRe.exec(s)) !== null) {
      if (m.index > lastIdx) {
        parent.appendChild(document.createTextNode(s.slice(lastIdx, m.index)));
      }
      if (m[1]) {
        parent.appendChild(el('mark', { className: 'tc-fts-mark', text: m[2] }));
      } else if (m[3]) {
        parent.appendChild(el('code', { className: 'tc-md-code', text: m[3].slice(1, -1) }));
      } else if (m[4]) {
        const a = el('a', {
          className: 'tc-md-link',
          text: m[5],
          attrs: { href: m[6], target: '_blank', rel: 'noopener noreferrer' },
        });
        parent.appendChild(a);
      } else if (m[7]) {
        const strong = el('strong');
        const em = el('em');
        appendInlineMarkdown(em, m[8]);
        strong.appendChild(em);
        parent.appendChild(strong);
      } else if (m[9]) {
        const strong = el('strong');
        appendInlineMarkdown(strong, m[10]);
        parent.appendChild(strong);
      } else if (m[11]) {
        const em = el('em');
        appendInlineMarkdown(em, m[12]);
        parent.appendChild(em);
      } else if (m[13]) {
        const a = el('a', {
          className: 'tc-md-link',
          text: m[13],
          attrs: { href: m[13], target: '_blank', rel: 'noopener noreferrer' },
        });
        parent.appendChild(a);
      }
      lastIdx = tokenRe.lastIndex;
    }
    if (lastIdx < s.length) {
      parent.appendChild(document.createTextNode(s.slice(lastIdx)));
    }
  }

  // Helper: render a unified diff (`diff --git`, `@@`, `-`, `+`) into color-coded DOM lines
  function renderUnifiedDiffDom(diffText) {
    const wrap = el('div', { className: 'tc-udiff' });
    const lines = String(diffText || '').split('\n');
    for (const ln of lines) {
      let cls = 'tc-udiff-line ctx';
      if (ln.startsWith('diff --git ')) cls = 'tc-udiff-line file';
      else if (ln.startsWith('@@')) cls = 'tc-udiff-line hunk';
      else if (ln.startsWith('+++ ') || ln.startsWith('--- ')) cls = 'tc-udiff-line meta';
      else if (ln.startsWith('+')) cls = 'tc-udiff-line add';
      else if (ln.startsWith('-')) cls = 'tc-udiff-line del';
      wrap.appendChild(el('div', { className: cls, text: ln || ' ' }));
    }
    return wrap;
  }

  // Helper: render <<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE block as red/green diff pair
  function renderSearchReplaceBlockDom(searchText, replaceText) {
    const wrap = el('div', { className: 'tc-sr-wrap' });
    wrap.appendChild(el('div', { className: 'tc-diff-block removed' }, [
      el('div', { className: 'tc-diff-label', text: '− SEARCH' }),
      el('pre', { className: 'tc-diff-pre', text: searchText }),
    ]));
    wrap.appendChild(el('div', { className: 'tc-diff-block added' }, [
      el('div', { className: 'tc-diff-label', text: '+ REPLACE' }),
      el('pre', { className: 'tc-diff-pre', text: replaceText }),
    ]));
    return wrap;
  }

  // Helper: render styled HTML table from header array + rows array
  function buildStyledTableDom(headers, rows) {
    const thead = el('thead', null, [
      el('tr', null, headers.map((h) => {
        const th = el('th');
        appendInlineMarkdown(th, h);
        return th;
      })),
    ]);
    const tbody = el('tbody');
    for (const r of rows) {
      const padded = headers.map((_, idx) => (r[idx] != null ? r[idx] : ''));
      const tr = el('tr', null, padded.map((c) => {
        const td = el('td');
        appendInlineMarkdown(td, c);
        return td;
      }));
      tbody.appendChild(tr);
    }
    return el('div', { className: 'tc-md-table-wrap' }, [
      el('table', { className: 'tc-md-table' }, [thead, tbody]),
    ]);
  }

  // ── Pure-DOM Block Markdown Renderer (Headings, Lists, Tables, Code, Diffs, Quotes) ──
  function renderMarkdownDom(rawText, opts) {
    const reflowed = (opts && opts.noReflow) ? String(rawText || '') : reflowMarkdownText(rawText);
    const frag = document.createDocumentFragment();
    if (!reflowed) return frag;

    const lines = reflowed.split('\n');
    let i = 0;

    while (i < lines.length) {
      const ln = lines[i];
      const t = ln.trim();
      if (!t) {
        i++;
        continue;
      }

      // Fenced code block (with special rendering for ```diff blocks!)
      const fenceM = t.match(/^```([a-zA-Z0-9_+-]*)/);
      if (fenceM) {
        const lang = fenceM[1] || 'code';
        const codeLines = [];
        i++;
        while (i < lines.length && !/^```/.test(lines[i].trim())) {
          codeLines.push(lines[i]);
          i++;
        }
        if (i < lines.length) i++;
        const codeText = codeLines.join('\n');
        const copyBtn = el('button', {
          className: 'tc-ctrl-btn',
          text: 'COPY',
          on: {
            click: (ev) => {
              ev.stopPropagation();
              if (navigator.clipboard) navigator.clipboard.writeText(codeText).catch(() => {});
              copyBtn.textContent = 'COPIED';
              setTimeout(() => { copyBtn.textContent = 'COPY'; }, 1200);
            },
          },
        });
        const isDiffCode = lang.toLowerCase() === 'diff' || /^diff --git /m.test(codeText);
        const box = el('div', { className: 'tc-md-codeblock' }, [
          el('div', { className: 'tc-md-codebar' }, [
            el('span', { className: 'tc-md-codelang', text: isDiffCode ? 'diff' : lang }),
            copyBtn,
          ]),
          isDiffCode ? renderUnifiedDiffDom(codeText) : el('pre', { className: 'tc-md-pre', text: codeText }),
        ]);
        frag.appendChild(box);
        continue;
      }

      // SEARCH / REPLACE edit block (`<<<<<<< SEARCH ... ======= ... >>>>>>> REPLACE`)
      if (/^<<<<<<<\s*SEARCH/i.test(t)) {
        const sLines = [];
        const rLines = [];
        let inReplace = false;
        i++;
        while (i < lines.length && !/^>>>>>>>\s*REPLACE/i.test(lines[i].trim())) {
          if (!inReplace && /^=======\s*$/.test(lines[i].trim())) {
            inReplace = true;
          } else if (inReplace) {
            rLines.push(lines[i]);
          } else {
            sLines.push(lines[i]);
          }
          i++;
        }
        if (i < lines.length) i++;
        frag.appendChild(renderSearchReplaceBlockDom(sLines.join('\n'), rLines.join('\n')));
        continue;
      }

      // Forum / Thread / Section Divider header (`===== 50532786 | Title | ...`)
      const eqBannerM = t.match(/^={5,}\s*(.+?)\s*={0,}$/);
      if (eqBannerM && eqBannerM[1].trim().length > 2) {
        const hdr = el('div', { className: 'tc-section-strip' });
        appendInlineMarkdown(hdr, eqBannerM[1].trim());
        frag.appendChild(hdr);
        i++;
        continue;
      }

      // Fixed-Width Dashed CLI Table (e.g. USER_ID  USERNAME  PLATFORM ... / ------  ------ ...)
      if (i + 1 < lines.length && isDashedColumnRule(lines[i + 1])) {
        const cols = parseFixedWidthColumns(lines[i + 1]);
        if (cols.length >= 2) {
          const headers = sliceFixedWidthRow(ln, cols);
          i += 2;
          const rows = [];
          while (i < lines.length && lines[i].trim() && !isMarkdownBlockStart(lines[i])) {
            rows.push(sliceFixedWidthRow(lines[i], cols));
            i++;
          }
          frag.appendChild(buildStyledTableDom(headers, rows));
          continue;
        }
      }

      // Heading (# .. ####)
      const hM = t.match(/^(#{1,4})\s+(.+)$/);
      if (hM) {
        const lvl = Math.min(4, hM[1].length);
        const hEl = el(`h${lvl + 2 > 6 ? 6 : lvl + 2}`, { className: `tc-md-h tc-md-h${lvl}` });
        appendInlineMarkdown(hEl, hM[2]);
        frag.appendChild(hEl);
        i++;
        continue;
      }

      // GFM Pipe Table (with or without outer pipes, respecting escaped \| and `a|b`)
      if (t.includes('|') && i + 1 < lines.length && isPipeSeparatorRow(lines[i + 1])) {
        const headers = splitPipeTableRow(t);
        i += 2;
        const rows = [];
        while (
          i < lines.length &&
          lines[i].trim() &&
          lines[i].includes('|') &&
          !isPipeSeparatorRow(lines[i]) &&
          !(i + 1 < lines.length && isPipeSeparatorRow(lines[i + 1]))
        ) {
          rows.push(splitPipeTableRow(lines[i]));
          i++;
        }
        frag.appendChild(buildStyledTableDom(headers, rows));
        continue;
      }

      // Unicode directory tree / ASCII box-drawing block (including optional root dir header line like "memories/")
      if (isTreeOrBoxLine(ln) || (i + 1 < lines.length && isTreeOrBoxLine(lines[i + 1]) && /^[A-Za-z0-9_./-]+\/?$/.test(t))) {
        const treeLines = [];
        if (!isTreeOrBoxLine(ln)) {
          treeLines.push(ln);
          i++;
        }
        while (i < lines.length && (isTreeOrBoxLine(lines[i]) || (treeLines.length > 0 && /^\s+\S+\/$/.test(lines[i])))) {
          treeLines.push(lines[i]);
          i++;
        }
        frag.appendChild(el('pre', { className: 'tc-tree-pre', text: treeLines.join('\n') }));
        continue;
      }

      // Blockquote
      if (/^>\s?/.test(t)) {
        const qLines = [];
        while (i < lines.length && /^>\s?/.test(lines[i].trim())) {
          qLines.push(lines[i].trim().replace(/^>\s?/, ''));
          i++;
        }
        const bq = el('blockquote', { className: 'tc-md-quote' });
        appendInlineMarkdown(bq, qLines.join(' '));
        frag.appendChild(bq);
        continue;
      }

      // Unordered list
      if (/^[-*+•]\s+/.test(t)) {
        const ul = el('ul', { className: 'tc-md-list' });
        while (i < lines.length && /^[-*+•]\s+/.test(lines[i].trim())) {
          const li = el('li');
          appendInlineMarkdown(li, lines[i].trim().replace(/^[-*+•]\s+/, ''));
          ul.appendChild(li);
          i++;
        }
        frag.appendChild(ul);
        continue;
      }

      // Ordered list
      if (/^\d+[.)]\s+/.test(t)) {
        const ol = el('ol', { className: 'tc-md-list tc-md-olist' });
        while (i < lines.length && /^\d+[.)]\s+/.test(lines[i].trim())) {
          const li = el('li');
          appendInlineMarkdown(li, lines[i].trim().replace(/^\d+[.)]\s+/, ''));
          ol.appendChild(li);
          i++;
        }
        frag.appendChild(ol);
        continue;
      }

      // Regular paragraph
      const pLines = [t];
      i++;
      while (i < lines.length && lines[i].trim() && !isMarkdownBlockStart(lines[i]) && !(i + 1 < lines.length && isDashedColumnRule(lines[i + 1]))) {
        pLines.push(lines[i].trim());
        i++;
      }
      const p = el('p', { className: 'tc-md-p' });
      appendInlineMarkdown(p, pLines.join(' '));
      frag.appendChild(p);
    }

    return frag;
  }

  // ── Structured Tool Call & Diff Renderer (eliminates \n-escaped JSON walls!) ──
  function renderToolBodyDom(toolName, rawText) {
    const frag = document.createDocumentFragment();
    const argsObj = safeParseJson(rawText);

    if (!argsObj) {
      if (/<<<<<<<\s*SEARCH/i.test(rawText)) {
        frag.appendChild(renderMarkdownDom(rawText, { noReflow: true }));
        return frag;
      }
      const cleanLines = String(rawText || '')
        .split('\n')
        .map((l) => l.trim())
        .filter((l) => l && !/^▸?\s*Native Tool Call:/i.test(l));
      frag.appendChild(el('pre', { className: 'tc-tool-pre', text: cleanLines.join('\n') || rawText }));
      return frag;
    }

    const tLow = String(toolName || '').toLowerCase();

    // 1. file_edit (single target/replacement OR multi-hunk `edits: [...]` OR SEARCH/REPLACE `proposed_patch`)
    if ((tLow === 'file_edit' || tLow === 'code_symbol_patch') && (argsObj.target != null || argsObj.replacement != null || Array.isArray(argsObj.edits))) {
      if (argsObj.path) {
        frag.appendChild(el('div', { className: 'tc-tool-kv-row' }, [
          el('span', { className: 'tc-tool-key', text: 'FILE' }),
          el('code', { className: 'tc-tool-path', text: String(argsObj.path) }),
        ]));
      }
      const hunks = Array.isArray(argsObj.edits)
        ? argsObj.edits
        : [{ target: argsObj.target, replacement: argsObj.replacement }];
      hunks.forEach((hk, idx) => {
        if (!hk || typeof hk !== 'object') return;
        const suffix = hunks.length > 1 ? ` #${idx + 1}` : '';
        if (hk.target != null) {
          frag.appendChild(el('div', { className: 'tc-diff-block removed' }, [
            el('div', { className: 'tc-diff-label', text: `− TARGET${suffix} (REPLACED)` }),
            el('pre', { className: 'tc-diff-pre', text: String(hk.target) }),
          ]));
        }
        if (hk.replacement != null) {
          frag.appendChild(el('div', { className: 'tc-diff-block added' }, [
            el('div', { className: 'tc-diff-label', text: `+ REPLACEMENT${suffix}` }),
            el('pre', { className: 'tc-diff-pre', text: String(hk.replacement) }),
          ]));
        }
      });
      return frag;
    }

    // 2. bash_exec -> Clean terminal command box
    if ((tLow === 'bash_exec' || tLow === 'container_exec' || tLow === 'sandbox_exec') && argsObj.command) {
      const restKeys = Object.entries(argsObj).filter(([k]) => k !== 'command');
      if (restKeys.length) {
        frag.appendChild(el('div', { className: 'tc-tool-kv-strip' }, restKeys.map(([k, v]) =>
          el('span', { className: 'tc-tool-chip' }, [
            el('span', { className: 'tc-tool-key', text: k }),
            el('code', { className: 'tc-tool-val', text: typeof v === 'string' ? v : JSON.stringify(v) }),
          ])
        )));
      }
      frag.appendChild(el('div', { className: 'tc-shell-box' }, [
        el('span', { className: 'tc-shell-prompt', text: '$' }),
        el('pre', { className: 'tc-shell-cmd', text: String(argsObj.command) }),
      ]));
      return frag;
    }

    // 3. Generic structured parameter renderer: short scalars as chips, long/multiline strings as formatted blocks
    const chips = [];
    const blocks = [];
    Object.entries(argsObj).forEach(([k, v]) => {
      const strVal = typeof v === 'string' ? v : JSON.stringify(v, null, 2);
      if (typeof v === 'string' && (strVal.includes('\n') || strVal.length > 100)) {
        blocks.push([k, strVal]);
      } else if (typeof v === 'object' && v !== null && strVal.length > 90) {
        blocks.push([k, strVal]);
      } else {
        chips.push([k, typeof v === 'string' ? v : JSON.stringify(v)]);
      }
    });

    if (chips.length) {
      frag.appendChild(el('div', { className: 'tc-tool-kv-strip' }, chips.map(([k, v]) =>
        el('span', { className: 'tc-tool-chip' }, [
          el('span', { className: 'tc-tool-key', text: k }),
          el('code', { className: 'tc-tool-val', text: v }),
        ])
      )));
    }
    blocks.forEach(([k, v]) => {
      if (/<<<<<<<\s*SEARCH/i.test(v)) {
        frag.appendChild(el('div', { className: 'tc-tool-block' }, [
          el('div', { className: 'tc-tool-block-label', text: k }),
          renderMarkdownDom(v, { noReflow: true }),
        ]));
      } else {
        frag.appendChild(el('div', { className: 'tc-tool-block' }, [
          el('div', { className: 'tc-tool-block-label', text: k }),
          el('pre', { className: 'tc-tool-pre', text: v }),
        ]));
      }
    });
    return frag;
  }

  // ── Structured Observation, Recall.db, Diff & File-Read Gutter Renderer ───────
  function tryRenderRecallRowsDom(rawBody) {
    const lines = rawBody.split('\n').map((l) => l.trim()).filter(Boolean);
    if (!lines.length) return null;
    const recallRx = /^(journal|memory|memories|scene|scenes|doc|docs|transcript|notes|operator|recall|episodes?)\|([^|]+)\|(.*)$/i;
    const matched = lines.filter((l) => recallRx.test(l));
    // Require majority of lines to be structured recall rows
    if (matched.length === 0 || matched.length < Math.ceil(lines.length * 0.5)) return null;

    const list = el('div', { className: 'tc-recall-list' });
    for (const ln of lines) {
      const m = ln.match(recallRx);
      if (m) {
        const src = m[1].toUpperCase();
        const title = m[2].trim();
        const snippet = m[3].trim();
        const snipEl = el('div', { className: 'tc-recall-snippet' });
        appendInlineMarkdown(snipEl, snippet);
        list.appendChild(el('div', { className: 'tc-recall-item' }, [
          el('div', { className: 'tc-recall-head' }, [
            el('span', { className: 'tc-recall-src', text: src }),
            el('span', { className: 'tc-recall-title', text: title }),
          ]),
          snipEl,
        ]));
      } else {
        const extra = el('div', { className: 'tc-recall-extra' });
        appendInlineMarkdown(extra, ln);
        list.appendChild(extra);
      }
    }
    return list;
  }

  function tryRenderLineNumberedCodeDom(rawBody) {
    const lines = rawBody.split('\n');
    let headerText = '';
    const codeRows = [];
    for (const ln of lines) {
      const t = ln.trim();
      if (!t && !codeRows.length) continue;
      const startM = t.match(/^---\s*start of\s+(.+?)\s*---$/i);
      if (startM) { headerText = startM[1]; continue; }
      if (/^---\s*end of chunk\b/i.test(t) || /^●\s*Showing lines\b/i.test(t)) continue;
      const numM = ln.match(/^\s*(\d+):\s?(.*)$/);
      if (numM) {
        codeRows.push([numM[1], numM[2]]);
      } else if (codeRows.length > 0 && t === '') {
        codeRows.push(['', '']);
      } else {
        return null;
      }
    }
    if (codeRows.length < 3) return null;
    const box = el('div', { className: 'tc-gutter-box' });
    if (headerText) {
      box.appendChild(el('div', { className: 'tc-gutter-header', text: headerText }));
    }
    const table = el('div', { className: 'tc-gutter-lines' });
    for (const [num, code] of codeRows) {
      table.appendChild(el('div', { className: 'tc-gutter-row' }, [
        el('span', { className: 'tc-gutter-num', text: num }),
        el('span', { className: 'tc-gutter-code', text: code || ' ' }),
      ]));
    }
    box.appendChild(table);
    return box;
  }

  function renderObservationBodyDom(rawText) {
    const frag = document.createDocumentFragment();
    const lines = String(rawText || '').split('\n');
    const digestLines = [];
    const bodyLines = [];
    let inBody = false;

    for (const ln of lines) {
      const t = ln.trim();
      if (!t && !inBody) continue;
      if (/^✓\s*Observation received from\b/i.test(t) || /^`?\d{2}:\d{2}:\d{2}`?\s*\*\*ok:\*\*\s*Observation received/i.test(t)) {
        continue; // already shown in header
      }
      if (/^\[DEBUG:\s*Observation/i.test(t)) {
        inBody = true;
        continue;
      }
      if (/^↳\s*Digest:/i.test(t)) {
        digestLines.push(t.replace(/^↳\s*Digest:\s*/i, ''));
        continue;
      }
      if (/^\[digest\]/i.test(t)) continue;
      inBody = true;
      bodyLines.push(ln);
    }

    if (digestLines.length) {
      const digText = digestLines.join('\n').replace(/\\n/g, '\n');
      const digBody = el('div', { className: 'tc-obs-digest-body' });
      appendInlineMarkdown(digBody, digText);
      frag.appendChild(el('div', { className: 'tc-obs-digest' }, [
        el('div', { className: 'tc-obs-digest-label', text: 'DIGEST' }),
        digBody,
      ]));
    }

    const rawBody = bodyLines.join('\n').trim();
    if (rawBody) {
      // 1. recall.db FTS5 rows (`journal|title|snippet with >>>hit<<<`)
      const recallDom = tryRenderRecallRowsDom(rawBody);
      if (recallDom) {
        frag.appendChild(recallDom);
        return frag;
      }
      // 2. Unified git diff output
      if (/^diff --git /m.test(rawBody) || (/^---\s+\S+/m.test(rawBody) && /^\+\+\+\s+\S+/m.test(rawBody) && /^@@\s+-\d+/m.test(rawBody))) {
        frag.appendChild(renderUnifiedDiffDom(rawBody));
        return frag;
      }
      // 3. SEARCH / REPLACE edit block
      if (/^<<<<<<<\s*SEARCH/im.test(rawBody)) {
        frag.appendChild(renderMarkdownDom(rawBody, { noReflow: true }));
        return frag;
      }
      // 4. Fixed-width dashed CLI table inside observation (e.g. reputation / sqlite3 -column)
      const bodyArr = rawBody.split('\n');
      if (bodyArr.length >= 2 && isDashedColumnRule(bodyArr[1])) {
        const cols = parseFixedWidthColumns(bodyArr[1]);
        if (cols.length >= 2) {
          const headers = sliceFixedWidthRow(bodyArr[0], cols);
          const rows = bodyArr.slice(2).filter((l) => l.trim()).map((l) => sliceFixedWidthRow(l, cols));
          frag.appendChild(buildStyledTableDom(headers, rows));
          return frag;
        }
      }
      // 5. Line-numbered file_read / code_symbol_get snippet
      const gutterDom = tryRenderLineNumberedCodeDom(rawBody);
      if (gutterDom) {
        frag.appendChild(gutterDom);
        return frag;
      }
      // 6. Text containing FTS5 >>>hit<<< markers (non-pipe recall output)
      if (rawBody.includes('>>>') && rawBody.includes('<<<')) {
        const markPre = el('div', { className: 'tc-obs-pre' });
        appendInlineMarkdown(markPre, rawBody);
        frag.appendChild(markPre);
        return frag;
      }
      // 7. Default pretty JSON or raw preformatted output
      const formatted = prettyTryJson(rawBody);
      frag.appendChild(el('pre', { className: 'tc-obs-pre', text: formatted }));
    } else if (!digestLines.length) {
      frag.appendChild(el('pre', { className: 'tc-obs-pre', text: String(rawText || '').trim() }));
    }
    return frag;
  }

  // ── Honeydew Checklist Card Renderer ─────────────────────────────────────────
  function renderHoneydewBodyDom(rawText) {
    const frag = document.createDocumentFragment();
    const list = el('div', { className: 'tc-hd-list' });
    const lines = String(rawText || '').split('\n');
    let count = 0;
    for (const ln of lines) {
      const m = ln.trim().match(/^\[([ ✓xX])\]\s*(Step\s+\d+:)\s*(.+)$/i);
      if (m) {
        count++;
        const done = m[1].trim() !== '';
        const row = el('div', { className: 'tc-hd-item' + (done ? ' done' : '') }, [
          el('span', { className: 'tc-hd-check', text: done ? '✓' : '○' }),
          el('span', { className: 'tc-hd-step', text: m[2] }),
          el('span', { className: 'tc-hd-desc', text: m[3] }),
        ]);
        list.appendChild(row);
      }
    }
    if (count > 0) {
      frag.appendChild(list);
    } else {
      frag.appendChild(el('div', { className: 'tc-md-p', text: rawText }));
    }
    return frag;
  }

  function renderCardBody(rec) {
    if (!rec || !rec.body) return;
    if (rec.kind === 'thought' || rec.kind === 'prose' || rec.kind === 'banner') {
      rec.body.replaceChildren(renderMarkdownDom(rec.text));
    } else if (rec.kind === 'tool') {
      rec.body.replaceChildren(renderToolBodyDom(rec.toolName, rec.text));
    } else if (rec.kind === 'observation') {
      rec.body.replaceChildren(renderObservationBodyDom(rec.text));
    } else if (rec.kind === 'honeydew') {
      rec.body.replaceChildren(renderHoneydewBodyDom(rec.text));
    } else {
      rec.body.textContent = rec.text;
    }

    // Single-line compact cards (success/error/system) don't need redundant body duplicating summary
    const isSingleLineCompact =
      (rec.kind === 'success' || rec.kind === 'error') &&
      !rec.text.includes('\n') &&
      rec.summary &&
      rec.summary.textContent === rec.text.trim();
    rec.root.classList.toggle('compact-single', !!isSingleLineCompact);
  }

  function scheduleBodyRender(rec) {
    if (!rec || rec._renderScheduled) return;
    rec._renderScheduled = true;
    requestAnimationFrame(() => {
      rec._renderScheduled = false;
      renderCardBody(rec);
    });
  }

  function createConsoleState(streamEl) {
    const st = {
      streamEl,
      filter: 'all',
      thoughtsCollapsedDefault: false,
      speedMode: getSpeedMode(),
      rawBuffer: '',
      turnCount: 0,
      thoughtCount: 0,
      toolCount: 0,
      activeTool: 'idle',
      parseState: {
        inThought: false,
        inThoughtFence: false,
        currentThoughtHasBody: false,
        inObs: false,
        inDetails: false,
        detailsMode: '',
        inDetailsFence: false,
        detailsToolName: '',
        inHoneydew: false,
        inHoneydewFence: false,
        activeKind: null,
      },
      currentCard: null,
      cards: [],
      pendingQueue: [],
      flushTimer: null,
      pinned: true,
    };

    streamEl.classList.add('tc-host');
    const shell = el('div', { className: 'tc-shell' });

    const turnPill = el('span', { className: 'tc-stat-pill', text: 'TURN 0' });
    const toolPill = el('span', { className: 'tc-stat-pill tool', text: 'TOOL: idle' });
    const thoughtPill = el('span', { className: 'tc-stat-pill thought', text: 'CoT: 0' });

    const filterBtns = {};
    const makeFilterBtn = (id, label) => {
      const b = el('button', {
        className: 'tc-filter-btn' + (id === 'all' ? ' active' : ''),
        text: label,
        on: {
          click: () => {
            st.filter = id;
            Object.entries(filterBtns).forEach(([k, btn]) => btn.classList.toggle('active', k === id));
            applyFilter(st);
          },
        },
      });
      filterBtns[id] = b;
      return b;
    };

    const speedSel = el('select', {
      className: 'tc-speed-select',
      title: 'Live transcript display pacing',
      on: {
        change: () => {
          st.speedMode = speedSel.value;
          setSpeedMode(st.speedMode);
        },
      },
    }, [
      el('option', { value: 'instant', text: 'Speed: Instant' }),
      el('option', { value: 'smooth', text: 'Speed: Smooth (60fps)' }),
      el('option', { value: 'reading', text: 'Speed: Reading' }),
    ]);
    speedSel.value = st.speedMode;

    const collapseBtn = el('button', {
      className: 'tc-ctrl-btn',
      text: 'FOLD CoT',
      title: 'Collapse or expand all Chain-of-Thought cards',
      on: {
        click: () => {
          st.thoughtsCollapsedDefault = !st.thoughtsCollapsedDefault;
          collapseBtn.textContent = st.thoughtsCollapsedDefault ? 'EXPAND CoT' : 'FOLD CoT';
          st.cards.forEach((c) => {
            if (c.kind === 'thought') c.root.classList.toggle('collapsed', st.thoughtsCollapsedDefault);
          });
        },
      },
    });

    const isInsideReader = streamEl.classList.contains('tc-reader-body');
    const popoutBtn = !isInsideReader ? el('button', {
      className: 'tc-ctrl-btn',
      text: 'FULLSCREEN',
      title: 'Open transcript in full-viewport reader',
      on: {
        click: () => {
          if (window.LodgeTranscriptConsole && typeof window.LodgeTranscriptConsole.openReaderModal === 'function') {
            window.LodgeTranscriptConsole.openReaderModal('Live Transcript Reader', st.rawBuffer || '', {
              subtitle: `Turn ${st.turnCount} · CoT ${st.thoughtCount} · Tool ${st.activeTool}`,
            });
          }
        },
      },
    }) : null;

    const toolbar = el('div', { className: 'tc-toolbar' }, [
      el('div', { className: 'tc-toolbar-group' }, [turnPill, toolPill, thoughtPill]),
      el('div', { className: 'tc-toolbar-group' }, [
        makeFilterBtn('all', 'ALL'),
        makeFilterBtn('thought', 'THOUGHTS'),
        makeFilterBtn('tool', 'TOOLS'),
        makeFilterBtn('prose', 'OUTPUT'),
        makeFilterBtn('raw', 'RAW'),
        collapseBtn,
        popoutBtn,
        speedSel,
      ]),
    ]);

    const feed = el('div', { className: 'tc-feed' });
    const rawPre = el('pre', { className: 'tc-raw-pre tc-hidden' });
    const jumpBtn = el('button', {
      className: 'tc-jump-btn',
      text: '↓ JUMP TO LIVE',
      on: {
        click: () => {
          st.pinned = true;
          streamEl._autoScrollPinned = true;
          jumpBtn.classList.remove('visible');
          streamEl.scrollTop = streamEl.scrollHeight;
        },
      },
    });

    shell.appendChild(toolbar);
    shell.appendChild(feed);
    shell.appendChild(rawPre);
    shell.appendChild(jumpBtn);
    streamEl.replaceChildren(shell);

    streamEl.addEventListener('scroll', () => {
      const dist = streamEl.scrollHeight - streamEl.scrollTop - streamEl.clientHeight;
      const atBottom = dist < 48;
      st.pinned = atBottom;
      streamEl._autoScrollPinned = atBottom;
      jumpBtn.classList.toggle('visible', !atBottom && st.cards.length > 0);
    }, { passive: true });

    st.els = { shell, feed, rawPre, jumpBtn, turnPill, toolPill, thoughtPill, speedSel };
    streamEl._tcState = st;
    return st;
  }

  function applyFilter(st) {
    const isRaw = st.filter === 'raw';
    st.els.feed.classList.toggle('tc-hidden', isRaw);
    st.els.rawPre.classList.toggle('tc-hidden', !isRaw);
    if (isRaw) {
      st.els.rawPre.textContent = st.rawBuffer || '(No raw output yet)';
      return;
    }
    st.cards.forEach((c) => {
      if (st.filter === 'all') {
        c.root.classList.remove('tc-hidden');
      } else if (st.filter === 'thought') {
        c.root.classList.toggle('tc-hidden', c.kind !== 'thought' && c.kind !== 'turn');
      } else if (st.filter === 'tool') {
        c.root.classList.toggle('tc-hidden', c.kind !== 'tool' && c.kind !== 'observation' && c.kind !== 'turn');
      } else if (st.filter === 'prose') {
        c.root.classList.toggle('tc-hidden', c.kind !== 'prose' && c.kind !== 'success' && c.kind !== 'error' && c.kind !== 'banner' && c.kind !== 'honeydew');
      }
    });
  }

  function updateHeader(st) {
    st.els.turnPill.textContent = `TURN ${st.turnCount}`;
    st.els.toolPill.textContent = `TOOL: ${st.activeTool}`;
    st.els.thoughtPill.textContent = `CoT: ${st.thoughtCount}`;
  }

  function cardSummaryText(text, kind) {
    const clean = String(text || '').trim();
    if (!clean) return '';
    if (kind === 'tool') {
      const args = safeParseJson(clean);
      if (args) {
        if (args.path) return String(args.path);
        if (args.command) return `$ ${String(args.command).split('\n')[0]}`;
        if (args.query) return String(args.query);
        if (args.seed) return String(args.seed);
        if (args.url) return String(args.url);
      }
    }
    const firstLine = clean.split('\n').find((ln) => ln.trim().length > 0) || clean;
    return firstLine.trim();
  }

  function buildTurnDivider(initialText) {
    const clean = initialText
      .replace(/^[─\s#]+/, '')
      .replace(/[─\s]+$/, '')
      .replace(/`\d{2}:\d{2}:\d{2}`\s*$/, '')
      .trim();
    const m = clean.match(/^(Turn\s+\d+\s*\/\s*\d+)\s*(?:[|:]\s*(.*))?$/i);
    const turnTag = m ? m[1].replace(/\s+/g, ' ').toUpperCase() : 'TURN';
    const stepDesc = m && m[2] ? m[2].replace(/^Active Honeydew:\s*/i, '').trim() : clean;
    return el('div', { className: 'tc-turn-divider' }, [
      el('span', { className: 'tc-turn-pill', text: turnTag }),
      el('span', { className: 'tc-turn-desc', text: stepDesc }),
    ]);
  }

  function startCard(st, kind, initialText) {
    if (kind === 'turn') {
      st.turnCount++;
      const m = initialText.match(/Turn\s+(\d+)/i);
      if (m) st.turnCount = Math.max(st.turnCount, parseInt(m[1], 10));
      const div = buildTurnDivider(initialText);
      const rec = { kind: 'turn', root: div, body: null, summary: null, meta: null, text: initialText };
      st.cards.push(rec);
      st.els.feed.appendChild(div);
      st.currentCard = null;
      updateHeader(st);
      return rec;
    }

    const badgeLabels = {
      thought: 'CHAIN OF THOUGHT',
      tool: 'TOOL CALL',
      observation: 'OBSERVATION',
      prose: 'GEORGE OUTPUT',
      error: 'ERROR',
      success: 'COMPLETE',
      banner: 'DIRECTIVE',
      honeydew: 'HONEYDEW PLAN',
      system: 'SYSTEM',
    };

    let badgeTxt = badgeLabels[kind] || 'LOG';
    let toolName = '';
    if (kind === 'thought') {
      st.thoughtCount++;
      st.parseState.currentThoughtHasBody = Boolean(String(initialText || '').trim());
    }
    if (kind === 'tool') {
      st.toolCount++;
      toolName = extractToolLabel(initialText);
      st.activeTool = toolName;
      badgeTxt = `TOOL · ${toolName}`;
    }
    if (kind === 'observation') {
      const obsM = initialText.match(/Observation received from\s+([a-zA-Z0-9_.:-]+)(?:\s+in\s+(\d+ms))?/i);
      if (obsM) {
        badgeTxt = obsM[2] ? `OBS · ${obsM[1]} · ${obsM[2]}` : `OBS · ${obsM[1]}`;
      }
    }

    const card = el('div', { className: `tc-card ${kind}` });
    if (kind === 'thought' && st.thoughtsCollapsedDefault) card.classList.add('collapsed');
    if (kind === 'system') card.classList.add('collapsed');

    const initSummary = kind === 'thought' || kind === 'prose'
      ? '' // body is already expanded in rich markdown; populate summary cleanly when collapsed or populated
      : cardSummaryText(initialText, kind);
    const summary = el('span', { className: 'tc-card-summary', text: initSummary });
    const meta = el('span', { className: 'tc-card-meta', text: formatCharCount(initialText.length) });

    const headRight = el('div', { className: 'tc-toolbar-group' }, [meta]);
    if (kind === 'observation' || kind === 'tool' || kind === 'prose' || kind === 'thought') {
      if (kind === 'observation' || kind === 'tool') {
        const expBtn = el('button', {
          className: 'tc-ctrl-btn',
          text: 'FULL',
          on: {
            click: (ev) => {
              ev.stopPropagation();
              card.classList.remove('collapsed');
              const full = card.classList.toggle('expanded-full');
              expBtn.textContent = full ? 'COMPACT' : 'FULL';
            },
          },
        });
        headRight.appendChild(expBtn);
      }
      const copyBtn = el('button', {
        className: 'tc-ctrl-btn',
        text: 'COPY',
        on: {
          click: (ev) => {
            ev.stopPropagation();
            if (navigator.clipboard) navigator.clipboard.writeText(rec.text).catch(() => {});
            copyBtn.textContent = 'COPIED';
            setTimeout(() => { copyBtn.textContent = 'COPY'; }, 1200);
          },
        },
      });
      headRight.appendChild(copyBtn);
    }

    const head = el('div', {
      className: 'tc-card-head',
      on: {
        click: () => {
          const isNowCollapsed = card.classList.toggle('collapsed');
          if (isNowCollapsed && !summary.textContent && rec.text) {
            summary.textContent = cardSummaryText(rec.text, rec.kind);
          } else if (!isNowCollapsed && (rec.kind === 'thought' || rec.kind === 'prose')) {
            summary.textContent = '';
          }
        },
      },
    }, [
      el('div', { className: 'tc-card-head-left' }, [
        el('span', { className: 'tc-card-badge', text: badgeTxt }),
        summary,
      ]),
      headRight,
    ]);

    const body = el('div', { className: 'tc-card-body' });

    card.appendChild(head);
    card.appendChild(body);
    st.els.feed.appendChild(card);

    const rec = { kind, toolName, root: card, body, summary, meta, text: initialText, _renderScheduled: false };
    renderCardBody(rec);
    if (card.classList.contains('collapsed') && !summary.textContent && rec.text) {
      summary.textContent = cardSummaryText(rec.text, rec.kind);
    }

    st.cards.push(rec);
    st.currentCard = rec;

    // Cap card DOM count cleanly so long 200-step tasks stay 60fps
    if (st.cards.length > 450) {
      const dropped = st.cards.shift();
      if (dropped && dropped.root && dropped.root.parentNode) dropped.root.parentNode.removeChild(dropped.root);
    }
    updateHeader(st);
    applyFilter(st);
    return rec;
  }

  function joinRaw(prev, next) {
    if (!prev) return next;
    if (!next) return prev;
    if (next === '\n') return prev.endsWith('\n\n') ? prev : prev + '\n';
    return prev + '\n' + next;
  }

  function ingestLine(st, rawLine, batchMode) {
    const parts = splitInlineTransitions(rawLine);
    for (const part of parts) {
      const clean = stripAnsi(part);
      st.rawBuffer = st.rawBuffer ? st.rawBuffer + '\n' + clean : clean;
      if (st.rawBuffer.length > 400000) st.rawBuffer = st.rawBuffer.slice(-340000);
      if (st.filter === 'raw') st.els.rawPre.textContent = st.rawBuffer;

      const seg = classifySegment(part, st.parseState);
      if (seg.kind === 'noop') continue;

      if (seg.cont && st.currentCard && st.currentCard.kind === seg.kind && st.currentCard.body) {
        const nextText = joinRaw(st.currentCard.text, seg.text);
        st.currentCard.text = nextText;
        st.currentCard.meta.textContent = formatCharCount(nextText.length);
        if (st.currentCard.kind === 'tool') {
          const betterSummary = cardSummaryText(nextText, 'tool');
          if (betterSummary) st.currentCard.summary.textContent = betterSummary;
        } else if (st.currentCard.root.classList.contains('collapsed') && !st.currentCard.summary.textContent && seg.text.trim()) {
          st.currentCard.summary.textContent = cardSummaryText(nextText, st.currentCard.kind);
        }
        if (batchMode) {
          st.currentCard._dirtyBatch = true;
        } else {
          scheduleBodyRender(st.currentCard);
        }
      } else {
        if (batchMode && st.currentCard && st.currentCard._dirtyBatch) {
          st.currentCard._dirtyBatch = false;
          renderCardBody(st.currentCard);
        }
        startCard(st, seg.kind, seg.text);
      }
    }
  }

  function scrollIfPinned(st) {
    if (!st.pinned) return;
    requestAnimationFrame(() => {
      if (st.pinned) st.streamEl.scrollTop = st.streamEl.scrollHeight;
    });
  }

  function flushQueue(st) {
    st.flushTimer = null;
    if (!st.pendingQueue.length) return;
    const mode = st.speedMode;
    const batchSize = mode === 'reading' ? 1 : mode === 'smooth' ? 4 : st.pendingQueue.length;
    for (let i = 0; i < batchSize && st.pendingQueue.length; i++) {
      ingestLine(st, st.pendingQueue.shift(), false);
    }
    scrollIfPinned(st);
    if (st.pendingQueue.length) {
      const delay = mode === 'reading' ? 45 : 16;
      st.flushTimer = setTimeout(() => flushQueue(st), delay);
    }
  }

  // ── Full-Viewport Pure-DOM Transcript Reader Modal (Time-Machine & Run Ledger) ──
  let readerModal = null;

  function ensureReaderModal() {
    if (readerModal) return readerModal;
    const titleEl = el('div', { className: 'tc-reader-title', text: 'Transcript' });
    const subtitleEl = el('div', { className: 'tc-reader-subtitle', text: '' });
    const vimBtn = el('button', { className: 'tc-ctrl-btn', text: 'OPEN IN VIM' });
    const closeBtn = el('button', {
      className: 'tc-ctrl-btn tc-reader-close',
      text: 'CLOSE',
      on: { click: () => overlay.classList.remove('open') },
    });
    const bodyEl = el('div', { className: 'tc-reader-body' });

    const dialog = el('div', { className: 'tc-reader-dialog' }, [
      el('div', { className: 'tc-reader-header' }, [
        el('div', { className: 'tc-reader-title-wrap' }, [titleEl, subtitleEl]),
        el('div', { className: 'tc-toolbar-group' }, [vimBtn, closeBtn]),
      ]),
      bodyEl,
    ]);

    const overlay = el('div', {
      className: 'tc-reader-overlay',
      on: {
        click: (ev) => {
          if (ev.target === overlay) overlay.classList.remove('open');
        },
      },
    }, [dialog]);

    document.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape' && overlay.classList.contains('open')) {
        overlay.classList.remove('open');
      }
    });

    document.body.appendChild(overlay);
    readerModal = { overlay, titleEl, subtitleEl, vimBtn, bodyEl };
    return readerModal;
  }

  window.LodgeTranscriptConsole = {
    renderBatch(streamEl, text) {
      if (!streamEl) return;
      const st = createConsoleState(streamEl);
      const lines = String(text || '').split('\n');
      const slice = lines.length > 3500 ? lines.slice(lines.length - 3500) : lines;
      for (const ln of slice) {
        if (!ln.trim() && st.cards.length === 0) continue;
        ingestLine(st, ln, true);
      }
      if (st.currentCard && st.currentCard._dirtyBatch) {
        st.currentCard._dirtyBatch = false;
        renderCardBody(st.currentCard);
      }
      scrollIfPinned(st);
    },

    appendChunk(streamEl, rawChunk) {
      if (!streamEl || rawChunk == null) return;
      const st = streamEl._tcState || createConsoleState(streamEl);
      st.speedMode = getSpeedMode();
      if (st.els && st.els.speedSel) st.els.speedSel.value = st.speedMode;

      const lines = String(rawChunk).split('\n');
      for (const ln of lines) st.pendingQueue.push(ln);

      if (st.speedMode === 'instant') {
        if (!st.flushTimer) {
          st.flushTimer = requestAnimationFrame(() => flushQueue(st));
        }
      } else if (!st.flushTimer) {
        st.flushTimer = setTimeout(() => flushQueue(st), 16);
      }
    },

    openReaderModal(title, text, opts) {
      const m = ensureReaderModal();
      m.titleEl.textContent = String(title || 'Transcript Reader');
      m.subtitleEl.textContent = (opts && opts.subtitle) ? String(opts.subtitle) : '';
      const vimPath = opts && opts.vimPath ? String(opts.vimPath) : '';
      if (vimPath && typeof window.openScriptInWorkbench === 'function') {
        m.vimBtn.style.display = '';
        m.vimBtn.onclick = () => {
          m.overlay.classList.remove('open');
          window.openScriptInWorkbench(vimPath);
        };
      } else {
        m.vimBtn.style.display = 'none';
      }
      m.overlay.classList.add('open');
      this.renderBatch(m.bodyEl, text || '(Empty transcript)');
      // Reader mode starts scrolled at top so the reader can start from Turn 1
      requestAnimationFrame(() => {
        if (m.bodyEl._tcState) m.bodyEl._tcState.pinned = false;
        m.bodyEl.scrollTop = 0;
      });
    },

    syncSpeedFromPacing(pacingNum) {
      const mode = pacingNum <= 0 ? 'instant' : pacingNum <= 35 ? 'reading' : 'smooth';
      document.querySelectorAll('.tc-host').forEach((host) => {
        if (host._tcState) {
          host._tcState.speedMode = mode;
          if (host._tcState.els && host._tcState.els.speedSel) {
            host._tcState.els.speedSel.value = mode;
          }
        }
      });
    },
  };
})();
