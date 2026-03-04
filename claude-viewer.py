#!/usr/bin/env python3
"""Claude Code CLI session viewer — live, dynamic HTTP server."""

import http.server
import json
import os
import glob
import re
import socket
import subprocess
import socketserver
import threading
import time
import sys
import urllib.parse
import webbrowser

CLAUDE_DIR = os.path.realpath(os.path.expanduser('~/.claude/projects'))
PORT = 8765

THINKING_LIMIT = 800
TOOL_RESULT_LIMIT = 2000
TOOL_INPUT_LIMIT = 500
TEXT_LIMIT = 6000

# ---------------------------------------------------------------------------
# Session title heuristic
# ---------------------------------------------------------------------------

_FILLERS = [
    r"^can\s+you\s+", r"^could\s+you\s+", r"^please\s+help\s+me\s+", r"^please\s+",
    r"^i\s+need\s+you\s+to\s+", r"^i\s+need\s+to\s+", r"^i\s+want\s+you\s+to\s+",
    r"^i\s+want\s+to\s+", r"^help\s+me\s+", r"^i'd\s+like\s+you\s+to\s+",
    r"^i'd\s+like\s+to\s+", r"^i\s+would\s+like\s+you\s+to\s+", r"^i\s+would\s+like\s+to\s+",
    r"^i'm\s+trying\s+to\s+", r"^i\s+am\s+trying\s+to\s+", r"^let's\s+", r"^let\s+me\s+",
    r"^how\s+do\s+i\s+", r"^how\s+to\s+", r"^remind\s+me\s+(?:of\s+|about\s+)?",
    r"^tell\s+me\s+", r"^in\s+one\s+of\s+the\s+recent\s+\w+\s+", r"^is\s+there\s+",
    r"^what\s+is\s+", r"^what\s+are\s+", r"^why\s+(?:is|does|do|doesn'?t|isn'?t)\s+",
]
_CMD_ARG = re.compile(
    r'^(?:read|check|look\s+at|open|view|show\s+me|examine|find)\s+.+?(?:,\s*|\s+and\s+)',
    re.IGNORECASE)
_DO_I_HAVE = re.compile(r'^do\s+i\s+have\s+(?:an?\s+)?', re.IGNORECASE)

def make_title(text):
    text = (text or '').strip()
    if not text:
        return 'Untitled session'
    for line in text.splitlines():
        line = line.strip()
        if line:
            text = line
            break
    for punct in ('. ', '? ', '! '):
        idx = text.find(punct)
        if 0 < idx < 120:
            text = text[:idx + 1]
            break
    m = _CMD_ARG.match(text)
    if m and len(text) - m.end() > 10:
        text = text[m.end():]
    m = _DO_I_HAVE.match(text)
    if m:
        text = text[m.end():]
    changed = True
    while changed:
        changed = False
        for pat in _FILLERS:
            m = re.match(pat, text, re.IGNORECASE)
            if m:
                text = text[m.end():]
                changed = True
                break
    text = re.sub(r'\bi\b', 'I', text)
    text = re.sub(r'[.,;:]+$', '', text).strip()
    if text:
        text = text[0].upper() + text[1:]
    if len(text) > 62:
        text = text[:60].rsplit(' ', 1)[0] + '…'
    return text or 'Untitled session'

# ---------------------------------------------------------------------------
# Session parser
# ---------------------------------------------------------------------------

def truncate(s, limit):
    s = str(s)
    return s if len(s) <= limit else s[:limit] + f'\n… [{len(s)-limit} chars truncated]'

def parse_session(filepath):
    session_id = os.path.basename(filepath).replace('.jsonl', '')
    raw = []
    with open(filepath, encoding='utf-8', errors='replace') as f:
        for line in f:
            try:
                raw.append(json.loads(line))
            except Exception:
                continue

    result_map = {}
    for obj in raw:
        if obj.get('type') == 'user' and obj.get('toolUseResult'):
            content = obj.get('message', {}).get('content', [])
            if isinstance(content, list):
                for r in content:
                    tid = r.get('tool_use_id', '')
                    text = r.get('content', '')
                    if not isinstance(text, str):
                        text = json.dumps(text)
                    result_map[tid] = {
                        'text': truncate(text, TOOL_RESULT_LIMIT),
                        'is_error': r.get('is_error', False),
                    }

    flat = []
    first_user = None
    first_ts = None
    for obj in raw:
        t = obj.get('type')
        if obj.get('isSidechain') or t not in ('user', 'assistant'):
            continue
        if t == 'user' and not obj.get('toolUseResult'):
            text = obj.get('message', {}).get('content', '')
            if not isinstance(text, str):
                continue
            text = text.strip()
            if not text or text.startswith('<') or text.startswith('Unknown skill:') or text.startswith('/'):
                continue
            if first_user is None:
                first_user = text
                first_ts = obj.get('timestamp')
            flat.append(('user', obj))
        elif t == 'assistant':
            flat.append(('assistant', obj))

    messages = []
    i = 0
    while i < len(flat):
        role, obj = flat[i]
        if role == 'user':
            messages.append({'role': 'user', 'text': obj.get('message', {}).get('content', ''), 'ts': obj.get('timestamp')})
            i += 1
        else:
            asst_objs = []
            while i < len(flat) and flat[i][0] == 'assistant':
                asst_objs.append(flat[i][1])
                i += 1
            tool_blocks, final_text, tool_count = [], None, 0
            MAX_TOOLS = 20
            for aobj in asst_objs:
                content = aobj.get('message', {}).get('content', [])
                if not isinstance(content, list):
                    continue
                aobj_texts = []
                for item in content:
                    if not isinstance(item, dict):
                        continue
                    btype = item.get('type')
                    if btype == 'tool_use' and tool_count < MAX_TOOLS:
                        tid = item.get('id', '')
                        inp = item.get('input', {})
                        desc = (inp.get('description') or inp.get('command') or
                                inp.get('pattern') or inp.get('file_path') or inp.get('query') or '')
                        result = result_map.get(tid, {})
                        tool_blocks.append({
                            'type': 'tool_use', 'name': item.get('name', ''),
                            'desc': str(desc)[:120], 'input': truncate(json.dumps(inp), TOOL_INPUT_LIMIT),
                            'result': result.get('text', ''), 'is_error': result.get('is_error', False),
                        })
                        tool_count += 1
                    elif btype == 'tool_use':
                        tool_count += 1
                    elif btype == 'text' and item.get('text', '').strip():
                        aobj_texts.append(item['text'])
                if aobj_texts:
                    final_text = '\n\n'.join(aobj_texts)
            skipped = tool_count - len(tool_blocks)
            if skipped > 0:
                tool_blocks.append({'type': 'tool_use', 'name': f'… {skipped} more tool calls', 'desc': '', 'input': '', 'result': '', 'is_error': False})
            blocks = tool_blocks + ([{'type': 'text', 'text': truncate(final_text, TEXT_LIMIT)}] if final_text else [])
            if blocks:
                messages.append({'role': 'assistant', 'blocks': blocks, 'ts': asst_objs[0].get('timestamp') if asst_objs else None})

    return {
        'id': session_id,
        'first_user': first_user or '',
        'first_ts': first_ts,
        'file_mtime': os.path.getmtime(filepath),
        'messages': messages,
    }

# ---------------------------------------------------------------------------
# In-memory cache (keyed by session id, invalidated when file mtime changes)
# ---------------------------------------------------------------------------

_cache = {}       # sid -> {'mtime': float, 'parsed_at': float, 'session': dict, 'title': str}
_cache_lock = threading.Lock()
_REPARSE_INTERVAL = 10  # seconds between re-parses of an actively-changing file

def _find_jsonl(sid):
    results = glob.glob(os.path.join(CLAUDE_DIR, '**', f'{sid}.jsonl'), recursive=True)
    return results[0] if results else None

def _needs_reparse(entry, mtime):
    """True if the cache entry is stale and enough time has passed to reparse."""
    if entry is None:
        return True
    if entry['mtime'] == mtime:
        return False
    # File changed — but don't reparse more often than _REPARSE_INTERVAL
    return (time.time() - entry['parsed_at']) >= _REPARSE_INTERVAL

def _store(sid, mtime, session, title):
    with _cache_lock:
        _cache[sid] = {'mtime': mtime, 'parsed_at': time.time(),
                       'session': session, 'title': title}

def get_session(sid):
    filepath = _find_jsonl(sid)
    if not filepath:
        return None
    mtime = os.path.getmtime(filepath)
    with _cache_lock:
        entry = _cache.get(sid)
    if not _needs_reparse(entry, mtime):
        return entry['session']
    session = parse_session(filepath)
    title = make_title(session['first_user'])
    session['title'] = title
    _store(sid, mtime, session, title)
    return session

def get_index():
    files = glob.glob(os.path.join(CLAUDE_DIR, '**', '*.jsonl'), recursive=True)
    index = []
    for f in sorted(files, key=os.path.getmtime, reverse=True):
        sid = os.path.basename(f).replace('.jsonl', '')
        mtime = os.path.getmtime(f)
        with _cache_lock:
            entry = _cache.get(sid)
        if not _needs_reparse(entry, mtime):
            s = entry['session']
            if s['messages']:
                index.append({'id': sid, 'title': entry['title'],
                              'first_ts': s['first_ts'], 'file_mtime': mtime})
        else:
            try:
                session = parse_session(f)
                if not session['messages']:
                    continue
                title = make_title(session['first_user'])
                session['title'] = title
                _store(sid, mtime, session, title)
                index.append({'id': sid, 'title': title,
                              'first_ts': session['first_ts'], 'file_mtime': mtime})
            except Exception as e:
                print(f'  parse error {sid[:8]}: {e}')
    return index

def search_sessions(query):
    query = query.strip().lower()
    if len(query) < 2:
        return []
    files = glob.glob(os.path.join(CLAUDE_DIR, '**', '*.jsonl'), recursive=True)
    results = []
    for f in sorted(files, key=os.path.getmtime, reverse=True):
        sid = os.path.basename(f).replace('.jsonl', '')
        mtime = os.path.getmtime(f)
        with _cache_lock:
            entry = _cache.get(sid)
        if entry and entry['mtime'] == mtime:
            session = entry['session']
            title = entry['title']
        else:
            try:
                session = parse_session(f)
                if not session['messages']:
                    continue
                title = make_title(session['first_user'])
                session['title'] = title
                _store(sid, mtime, session, title)
            except Exception:
                continue

        def _snippet(text, q):
            idx = text.lower().find(q)
            if idx < 0:
                return None
            s = max(0, idx - 50)
            e = min(len(text), idx + len(q) + 50)
            return ('…' if s > 0 else '') + text[s:e] + ('…' if e < len(text) else '')

        snippet = None
        if query in title.lower():
            snippet = title
        else:
            for msg in session['messages']:
                if snippet:
                    break
                if msg['role'] == 'user':
                    snippet = _snippet(msg.get('text', ''), query)
                elif msg['role'] == 'assistant':
                    for block in msg.get('blocks', []):
                        if block.get('type') == 'text':
                            snippet = _snippet(block.get('text', ''), query)
                        elif block.get('type') == 'tool_use':
                            for field in ('desc', 'input', 'result'):
                                snippet = _snippet(block.get(field, ''), query)
                                if snippet:
                                    break
                        if snippet:
                            break

        if snippet is not None:
            results.append({
                'id': sid, 'title': title, 'first_ts': session['first_ts'],
                'file_mtime': mtime, 'snippet': snippet[:180],
            })
    return results[:60]

# ---------------------------------------------------------------------------
# HTML (served from memory — no files written to disk)
# ---------------------------------------------------------------------------

INDEX_HTML = r'''<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Claude Sessions</title>
<style>
* { box-sizing: border-box; margin: 0; padding: 0; }
body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
       background: #0d1117; color: #e6edf3; display: flex; height: 100vh; overflow: hidden; }

#sidebar { width: 300px; background: #161b22; border-right: 1px solid #30363d;
           display: flex; flex-direction: column; overflow: hidden; flex-shrink: 0; }
#sidebar-header { padding: 14px 16px; font-size: 11px; font-weight: 600; color: #8b949e;
                  text-transform: uppercase; letter-spacing: 0.08em;
                  border-bottom: 1px solid #30363d; flex-shrink: 0;
                  display: flex; align-items: center; justify-content: space-between; }
#live-dot { width: 7px; height: 7px; border-radius: 50%; background: #3fb950; flex-shrink: 0; }
#search-wrapper { padding: 8px 10px; border-bottom: 1px solid #30363d; flex-shrink: 0; }
#search-input { width: 100%; padding: 5px 10px; background: #0d1117; border: 1px solid #30363d;
                border-radius: 6px; color: #e6edf3; font-size: 13px; outline: none; }
#search-input:focus { border-color: #58a6ff; }
#search-input::placeholder { color: #484f58; }
.search-count { font-size: 11px; color: #8b949e; padding: 5px 16px; border-bottom: 1px solid #21262d; }
.session-snippet { font-size: 11px; color: #8b949e; margin-top: 2px;
                   white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
#session-list { overflow-y: auto; flex: 1; }
.session-item { padding: 11px 16px; cursor: pointer; border-bottom: 1px solid #21262d; }
.session-item:hover { background: #1c2128; }
.session-item.active { background: #1f2d3d; border-left: 3px solid #58a6ff; padding-left: 13px; }
.session-title { font-size: 13px; color: #e6edf3; margin-bottom: 3px;
                 white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.session-date { font-size: 11px; color: #8b949e; }

#main { flex: 1; display: flex; flex-direction: column; overflow: hidden; }
#session-header { padding: 14px 24px; border-bottom: 1px solid #30363d;
                  background: #161b22; flex-shrink: 0; display: none; }
#session-header h2 { font-size: 15px; color: #e6edf3; font-weight: 600; }
#session-header .meta { font-size: 12px; color: #8b949e; margin-top: 3px; }
#messages { flex: 1; overflow-y: auto; padding: 32px 15%;
            display: flex; flex-direction: column; gap: 14px; }
#status { display: flex; align-items: center; justify-content: center;
          height: 100%; color: #484f58; font-size: 15px; }

.msg { max-width: 78%; }
.msg-user { align-self: flex-end; }
.msg-assistant { align-self: flex-start; }

.bubble { padding: 12px 16px; border-radius: 18px; font-size: 14px; line-height: 1.65; }
.msg-user .bubble { background: #1f6feb; color: #fff; border-bottom-right-radius: 4px; }
.msg-assistant .bubble { background: #1c2128; border: 1px solid #30363d; border-bottom-left-radius: 4px; }

.timestamp { font-size: 11px; color: #484f58; margin-top: 3px; }
.msg-assistant .timestamp { text-align: left; }
.msg-user .timestamp { text-align: right; }

details.tool-block { margin: 4px 0; border: 1px solid #30363d; border-radius: 8px; overflow: hidden; }
details.tool-block summary { padding: 7px 12px; background: #21262d; font-size: 12px; cursor: pointer;
                              user-select: none; display: flex; align-items: center; gap: 8px; list-style: none; }
details.tool-block summary::-webkit-details-marker { display: none; }
details.tool-block summary:hover { background: #2d333b; }
details.tool-block[open] summary { border-bottom: 1px solid #30363d; }
.tool-name { color: #79c0ff; font-weight: 600; flex-shrink: 0; }
.tool-desc { color: #8b949e; flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.tool-body { padding: 10px 12px; background: #0d1117; }
.tool-body pre { font-family: 'Fira Code', Consolas, monospace; font-size: 12px;
                 white-space: pre-wrap; word-break: break-all; margin: 0; }
.tool-in  { color: #8b949e; }
.tool-out { color: #cdd9e5; border-top: 1px solid #21262d; margin-top: 8px; padding-top: 8px; }
.tool-err { color: #f85149; border-top: 1px solid #21262d; margin-top: 8px; padding-top: 8px; }

.msg-text { font-size: 14px; line-height: 1.65; white-space: pre-wrap; word-break: break-word;
            font-family: inherit; margin: 0; }

::-webkit-scrollbar { width: 6px; }
::-webkit-scrollbar-track { background: transparent; }
::-webkit-scrollbar-thumb { background: #30363d; border-radius: 3px; }
</style>
</head>
<body>

<div id="sidebar">
  <div id="sidebar-header">
    <span>Claude Sessions</span>
    <span id="live-dot" title="Live — updates every 5s"></span>
  </div>
  <div id="search-wrapper">
    <input id="search-input" type="search" placeholder="Search sessions…" autocomplete="off">
  </div>
  <div id="session-list"></div>
</div>

<div id="main">
  <div id="session-header">
    <h2 id="header-title"></h2>
    <div class="meta" id="header-meta"></div>
  </div>
  <div id="messages"><div id="status">Select a session</div></div>
</div>

<script>
function fmtDate(ts) {
  if (!ts) return '';
  const d = new Date(ts);
  return d.toLocaleDateString('en-GB', {day:'2-digit', month:'short', year:'numeric'}) + ' ' +
         d.toLocaleTimeString('en-GB', {hour:'2-digit', minute:'2-digit'});
}
function esc(s) {
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

let currentGen = 0;
let activeMeta = null;
let allSessions = [];       // full index (always up to date)
let currentSessions = [];   // whatever is shown in sidebar right now
let knownMtimes = {};

// Event delegation — one listener handles all sidebar clicks
document.getElementById('session-list').addEventListener('click', function(e) {
  const item = e.target.closest('.session-item');
  if (!item) return;
  const sid = item.dataset.id;
  const meta = currentSessions.find(s => s.id === sid);
  if (!meta) return;
  document.querySelectorAll('.session-item').forEach(el => el.classList.remove('active'));
  item.classList.add('active');
  activeMeta = meta;
  renderSession(meta);
});

function buildSessionHtml(session) {
  const msgs = session.messages;
  let html = '';
  for (const m of msgs) {
    if (m.role === 'user') {
      html += '<div class="msg msg-user">' +
              '<div class="bubble"><pre class="msg-text">' + esc(m.text) + '</pre></div>' +
              (m.ts ? '<div class="timestamp">' + esc(fmtDate(m.ts)) + '</div>' : '') +
              '</div>';
    } else if (m.role === 'assistant') {
      html += '<div class="msg msg-assistant"><div class="bubble">';
      for (const b of m.blocks) {
        if (b.type === 'tool_use') {
          html += '<details class="tool-block">' +
                  '<summary><span class="tool-name">' + esc(b.name) + '</span>' +
                  '<span class="tool-desc">' + esc(b.desc || '') + '</span></summary>';
          if (b.input || b.result) {
            html += '<div class="tool-body">';
            if (b.input) html += '<pre class="tool-in">' + esc(b.input) + '</pre>';
            if (b.result) html += '<pre class="' + (b.is_error ? 'tool-err' : 'tool-out') + '">' + esc(b.result) + '</pre>';
            html += '</div>';
          }
          html += '</details>';
        } else if (b.type === 'text') {
          html += '<pre class="msg-text">' + esc(b.text) + '</pre>';
        }
      }
      html += '</div>' +
              (m.ts ? '<div class="timestamp">' + esc(fmtDate(m.ts)) + '</div>' : '') +
              '</div>';
    }
  }
  return html;
}

function renderSession(meta, autoScroll) {
  const gen = ++currentGen;
  const container = document.getElementById('messages');
  const header = document.getElementById('session-header');
  header.style.display = '';
  document.getElementById('header-title').textContent = meta.title;
  document.getElementById('header-meta').textContent = fmtDate(meta.first_ts);
  if (autoScroll !== false) {
    container.innerHTML = '<div id="status">Loading\u2026</div>';
  }

  fetch('sessions/' + meta.id + '.json?t=' + Date.now())
    .then(r => r.json())
    .then(session => {
      if (gen !== currentGen) return;
      activeMeta = Object.assign({}, meta, {file_mtime: session.file_mtime});
      const exchanges = session.messages.filter(m => m.role === 'user').length;
      document.getElementById('header-meta').textContent =
        fmtDate(meta.first_ts) + (meta.first_ts ? ' \u00b7 ' : '') +
        exchanges + ' exchange' + (exchanges !== 1 ? 's' : '');
      const atBottom = container.scrollHeight - container.scrollTop - container.clientHeight < 80;
      container.innerHTML = buildSessionHtml(session);
      if (autoScroll !== false || atBottom) container.scrollTop = container.scrollHeight;
    })
    .catch(e => {
      if (gen !== currentGen) return;
      container.innerHTML = '<div id="status">Error: ' + esc(String(e)) + '</div>';
    });
}

// --- Sidebar ---
function renderSidebar(sessions, showSnippets) {
  currentSessions = sessions;
  const activeId = activeMeta ? activeMeta.id : null;
  let html = '';
  if (showSnippets) {
    html += '<div class="search-count">' + sessions.length +
            ' result' + (sessions.length !== 1 ? 's' : '') + '</div>';
  }
  for (const meta of sessions) {
    html += '<div class="session-item' + (meta.id === activeId ? ' active' : '') +
            '" data-id="' + esc(meta.id) + '">' +
            '<div class="session-title">' + esc(meta.title) + '</div>';
    if (showSnippets && meta.snippet) {
      html += '<div class="session-snippet">' + esc(meta.snippet) + '</div>';
    } else {
      html += '<div class="session-date">' + fmtDate(meta.first_ts) + '</div>';
    }
    html += '</div>';
  }
  document.getElementById('session-list').innerHTML = html;
}

// --- Search ---
const searchInput = document.getElementById('search-input');
let searchTimer = null;

searchInput.addEventListener('input', function() {
  clearTimeout(searchTimer);
  const q = this.value.trim();
  if (!q) {
    renderSidebar(allSessions);
    return;
  }
  searchTimer = setTimeout(() => {
    fetch('search?q=' + encodeURIComponent(q) + '&t=' + Date.now())
      .then(r => r.json())
      .then(results => renderSidebar(results, true))
      .catch(() => {});
  }, 300);
});

// --- Live polling ---
function pollIndex() {
  fetch('index.json?t=' + Date.now())
    .then(r => r.json())
    .then(sessions => {
      let changed = sessions.length !== allSessions.length;
      if (!changed) {
        for (const s of sessions) {
          if (knownMtimes[s.id] !== s.file_mtime) { changed = true; break; }
        }
      }
      if (changed) {
        const newMtimes = {};
        sessions.forEach(s => { newMtimes[s.id] = s.file_mtime; });
        knownMtimes = newMtimes;
        allSessions = sessions;
        // Don't clobber search results if user is searching
        if (!searchInput.value.trim()) renderSidebar(sessions);
      }
      // Re-render active session if its file changed
      if (activeMeta) {
        const updated = sessions.find(s => s.id === activeMeta.id);
        if (updated && updated.file_mtime !== activeMeta.file_mtime) {
          activeMeta = updated;
          renderSession(updated, false);
        }
      }
    })
    .catch(() => {});
}

// Initial load
fetch('index.json?t=' + Date.now())
  .then(r => r.json())
  .then(sessions => {
    sessions.forEach(s => { knownMtimes[s.id] = s.file_mtime; });
    allSessions = sessions;
    renderSidebar(sessions);
  })
  .catch(e => {
    document.getElementById('status').textContent = 'Failed to load: ' + e;
  });

setInterval(pollIndex, 5000);
</script>
</body>
</html>
'''

INDEX_HTML_BYTES = INDEX_HTML.encode('utf-8')

# ---------------------------------------------------------------------------
# HTTP handler — serves HTML and JSON dynamically, nothing written to disk
# ---------------------------------------------------------------------------

class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            path = self.path.split('?')[0]
            if path in ('/', '/index.html'):
                self._send(200, 'text/html; charset=utf-8', INDEX_HTML_BYTES)
            elif path == '/index.json':
                data = json.dumps(get_index(), ensure_ascii=False).encode('utf-8')
                self._send(200, 'application/json; charset=utf-8', data)
            elif path == '/search':
                qs = urllib.parse.parse_qs(self.path.split('?', 1)[1] if '?' in self.path else '')
                q = qs.get('q', [''])[0]
                results = search_sessions(q)
                data = json.dumps(results, ensure_ascii=False).encode('utf-8')
                self._send(200, 'application/json; charset=utf-8', data)
            elif path.startswith('/sessions/') and path.endswith('.json'):
                sid = path[len('/sessions/'):-len('.json')]
                session = get_session(sid)
                if session is None:
                    self.send_error(404)
                    return
                data = json.dumps(session, ensure_ascii=False).encode('utf-8')
                self._send(200, 'application/json; charset=utf-8', data)
            else:
                self.send_error(404)
        except Exception as e:
            print(f'[handler error] {self.path}: {e}')
            try:
                self.send_error(500, str(e))
            except Exception:
                pass

    def _send(self, code, ctype, data):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-cache, no-store')
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args): pass
    def log_error(self, fmt, *args): print(f'[server] {fmt % args}')


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    address_family = socket.AF_INET6  # dual-stack: accepts both IPv4 and IPv6

    def server_bind(self):
        # IPV6_V6ONLY=0 → also accepts IPv4 (::ffff:127.0.0.1), handles Firefox's ::1
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    import argparse
    parser = argparse.ArgumentParser(description='Claude Code session viewer')
    parser.add_argument('--no-browser', action='store_true',
                        help='Start the server without opening a browser (useful in headless/container environments)')
    args = parser.parse_args()

    # Warm the cache so first page load is instant
    files = glob.glob(os.path.join(CLAUDE_DIR, '**', '*.jsonl'), recursive=True)
    if not files:
        print(f'No session files found in {CLAUDE_DIR}')
        return
    print(f'Loading {len(files)} sessions...')
    index = get_index()
    print(f'  {len(index)} sessions ready.')

    # Free the port
    if sys.platform == 'darwin':
        subprocess.run(f'lsof -ti :{PORT} | xargs kill -9', shell=True, capture_output=True)
    else:
        subprocess.run(['fuser', '-k', f'{PORT}/tcp'], capture_output=True)
    time.sleep(0.4)
    try:
        s = socket.socket(); s.connect(('127.0.0.1', PORT)); s.close()
        time.sleep(1.2)
    except ConnectionRefusedError:
        pass

    server = None
    for attempt in range(6):
        try:
            server = _Server(('::', PORT), _Handler)
            break
        except OSError as e:
            print(f'  Port {PORT} busy (attempt {attempt+1}/6): {e}')
            time.sleep(0.8)
    if server is None:
        print(f'\nERROR: Could not bind to port {PORT}.')
        print(f'Run:  fuser -k {PORT}/tcp   then try again.')
        return

    print(f'\nServing at http://localhost:{PORT}  (updates live every 5s)')
    print('Press Ctrl+C to stop.\n')
    if not args.no_browser:
        webbrowser.open(f'http://localhost:{PORT}')
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\nStopped.')
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
