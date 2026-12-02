'use strict';
/* Local RAG Hub admin console. Plain DOM only: untrusted text is always inserted with textContent / text nodes. */

const SOURCE_TYPES = ['local_folder', 'public_web', 'authenticated_web', 'webdav', 'ftp', 'google_drive', 'email', 'sql'];
const TRUST = ['official', 'approved', 'general', 'reference', 'blocked'];
const POLICIES = ['off', 'basic', 'strict', 'internal', 'corroborated'];
const STATUS_KIND = { succeeded: 'ok', partial: 'warn', failed: 'err', running: 'warn', queued: 'mute', cancelled: 'mute',
  verified: 'ok', partial_v: 'warn', unverified: 'mute', private: 'mute' };
const EVENT_TYPES = ['succeeded', 'partial', 'failed', 'auth_expired', 'disk_low', 'source_changed', 'verification_failed', 'recovered', 'watchdog_failed'];
const TYPE_HELP = {
  local_folder: '이 PC의 폴더 또는 네트워크 공유 폴더를 읽습니다. “윈도우 탐색기에서 폴더 선택”을 누르면 선택한 폴더가 경로와 읽기 허용 목록에 함께 등록됩니다.',
  public_web: '공개 웹사이트 또는 sitemap.xml을 수집합니다. 같은 도메인, 페이지 수, robots 정책을 config에서 제한합니다.',
  authenticated_web: '로그인이 필요한 웹사이트입니다. 열린 브라우저에서 사용자가 직접 로그인하며 비밀번호는 저장하지 않습니다.',
  webdav: 'WebDAV 서버 주소입니다. 비밀번호·토큰은 Credentials에 먼저 등록하고 여기서는 참조만 선택합니다.',
  ftp: 'SFTP(권장), FTPS 또는 FTP 서버입니다. SFTP는 서버 호스트 키 지문을 config에 지정해야 합니다.',
  google_drive: 'Google Drive 폴더 또는 검색 조건을 수집합니다. Credentials에 OAuth 토큰 JSON이 필요합니다.',
  email: 'IMAP 메일을 읽기 전용으로 수집합니다. 오수집 방지를 위해 제목/보낸사람/본문 필터가 반드시 필요합니다.',
  sql: 'DB를 읽기 전용 SELECT로 수집합니다. DSN은 Credentials에 저장하고 config에는 table 또는 SELECT query를 지정합니다.',
};
const SOURCE_EXAMPLES = {
  local_folder: { endpoint: 'D:\\RAG_DATA', file_types: 'pdf,docx,pptx,xlsx,txt,md', include: '**/*', exclude: '**/~$*\n**/.git/**\n**/node_modules/**', config: {} },
  public_web: { endpoint: 'https://docs.example.com/', file_types: 'html,pdf', include: '', exclude: '', config: { max_depth: 2, max_pages: 100, rate_limit_per_sec: 1, same_domain: true, robots_policy: 'respect' } },
  authenticated_web: { endpoint: 'https://portal.example.com/', file_types: 'html,pdf', include: '', exclude: '', config: { max_pages: 50, same_domain: true } },
  webdav: { endpoint: 'https://cloud.example.com/remote.php/dav/files/user/Documents/', file_types: 'pdf,docx,xlsx', include: '**/*', exclude: '**/~$*', config: { verify_tls: true } },
  ftp: { endpoint: 'sftp://files.example.com:22/incoming', file_types: 'pdf,csv,txt', include: '**/*', exclude: '', config: { host_key_fingerprint: 'SHA256:서버에서_확인한_지문' } },
  google_drive: { endpoint: 'Google Drive', file_types: 'pdf,docx,xlsx', include: '', exclude: '', config: { folder_id: '드라이브_폴더_ID' } },
  email: { endpoint: 'imap.example.com:993', file_types: 'pdf,docx,xlsx', include: '', exclude: '', config: { mailbox: 'INBOX', filters: { subject: '프로젝트', from: '@example.com' }, days_back: 30 } },
  sql: { endpoint: '읽기 전용 데이터베이스', file_types: '', include: '', exclude: '', config: { query: 'SELECT id, title, body, updated_at FROM documents', id_column: 'id', text_columns: ['title', 'body'] } },
};
const SOURCE_FIELD_HELP = [
  ['이름', '화면에 표시할 알아보기 쉬운 이름입니다.', '예: 기술문서, 회사 규정, 고객지원 메일'],
  ['유형', '자료가 있는 위치와 연결 방식을 선택합니다.', 'PC 폴더는 local_folder, 공개 사이트는 public_web'],
  ['Collection', '검색 결과를 논리적으로 나누는 자료 묶음입니다.', '처음에는 default를 사용해도 됩니다.'],
  ['Endpoint / 경로', '실제로 읽을 폴더·URL·서버 주소입니다.', '로컬 권장 예: D:\\RAG_DATA (D 드라이브 전체보다 전용 폴더 권장)'],
  ['자격증명', '비밀번호·토큰을 직접 쓰지 않고 Credentials에 저장한 항목을 선택합니다.', 'local_folder와 public_web은 보통 (없음)'],
  ['파일 형식', '수집할 확장자를 쉼표로 구분합니다. 비우면 서버 기본값을 사용합니다.', '예: pdf,docx,pptx,xlsx,txt,md'],
  ['포함 / 제외 패턴', '어떤 파일을 포함하거나 건너뛸지 줄 단위 glob 패턴으로 지정합니다.', '포함 **/* · 제외 **/~$*, **/.git/**'],
  ['신뢰 수준', '검색 결과에서 출처의 신뢰도를 표시하는 분류입니다.', '일반 자료는 general, 공식 원문은 official'],
  ['검증 정책', '원본 위치·접근성·메타데이터를 얼마나 엄격히 확인할지 정합니다.', '처음에는 basic 권장. 내용의 사실 여부를 판정하는 기능은 아닙니다.'],
  ['삭제 정책', '원본에서 사라진 문서를 색인에서 어떻게 처리할지 정합니다.', 'tombstone은 삭제 후보로 표시하고 바로 지우지 않아 안전합니다.'],
  ['스케줄', '자동으로 다시 읽을 주기를 지정합니다.', '30m(30분), 6h(6시간), 0 2 * * *(매일 02:00)'],
  ['config (JSON)', '유형별 고급 옵션입니다. 비밀번호·토큰은 절대 넣지 않습니다.', '모르면 예시 채우기를 사용하거나 {}로 둡니다.'],
];

const state = { tab: 'dashboard', timer: null, scope: null, csrf: '', localRecovery: false };

// ------------------------------------------------------------------ DOM helpers
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'text') el.textContent = v;
    else if (k.startsWith('on') && typeof v === 'function') el.addEventListener(k.slice(2), v);
    else if (k in el && k !== 'list') el[k] = v;
    else el.setAttribute(k, v === true ? '' : String(v));
  }
  for (const kid of kids.flat()) {
    if (kid === null || kid === undefined || kid === false) continue;
    el.appendChild(kid instanceof Node ? kid : document.createTextNode(String(kid)));
  }
  return el;
}
const $ = (sel) => document.querySelector(sel);
function clear(el) { el.replaceChildren(); return el; }
function fmtTime(ts) { return ts ? new Date(ts * 1000).toLocaleString('ko-KR') : '-'; }
function badge(text, kind) { return h('span', { class: 'badge ' + (kind || STATUS_KIND[text] || 'mute'), text: String(text) }); }
function pretty(obj) { return JSON.stringify(obj, null, 2); }
function out(obj) { return h('pre', { class: 'out', text: typeof obj === 'string' ? obj : pretty(obj) }); }
function field(label, control, hint, wide) {
  return h('div', { class: 'field' + (wide ? ' wide' : '') }, h('label', { text: label }), control, hint ? h('div', { class: 'hint', text: hint }) : null);
}
function table(headers, rows) {
  return h('div', { class: 'tablewrap' }, h('table', {}, h('thead', {}, h('tr', {}, headers.map((x) => h('th', { text: x })))),
    h('tbody', {}, rows.length ? rows : [h('tr', {}, h('td', { colspan: headers.length, class: 'muted', text: '데이터가 없습니다.' }))])));
}
function select(options, value, props) {
  const el = h('select', props || {}, options.map((o) => {
    const [val, label] = Array.isArray(o) ? o : [o, o];
    return h('option', { value: val, text: label });
  }));
  if (value !== undefined) el.value = value;
  return el;
}
function toast(msg, kind) {
  const t = $('#toast');
  t.textContent = msg;
  t.className = 'toast show ' + (kind || '');
  clearTimeout(toast.t);
  toast.t = setTimeout(() => { t.className = 'toast'; }, 4500);
}
function lines(text) { return (text || '').split('\n').map((s) => s.trim()).filter(Boolean); }

// ------------------------------------------------------------------ API
async function api(method, path, body) {
  return request(method, '/api/v1' + path, body);
}
async function request(method, path, body) {
  const headers = {};
  if (method !== 'GET') headers['X-CSRF-Token'] = state.csrf;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const resp = await fetch(path, {
    method, headers,
    body: body !== undefined ? JSON.stringify(body) : undefined, cache: 'no-store',
  });
  if (resp.status === 401 && state.scope) {
    location.replace('/login');
    throw new Error('인증 필요');
  }
  if (resp.status === 204) return null;
  const ct = resp.headers.get('content-type') || '';
  const data = ct.includes('json') ? await resp.json() : await resp.text();
  if (!resp.ok) {
    const msg = (data && (data.error || data.detail)) || ('HTTP ' + resp.status);
    throw new Error(typeof msg === 'string' ? msg : pretty(msg));
  }
  return data;
}
async function act(fn, okMsg) {
  try { const r = await fn(); if (okMsg) toast(okMsg, 'ok'); return r; } catch (e) { toast(e.message, 'err'); return undefined; }
}

// ------------------------------------------------------------------ navigation / login
function stopTimer() { if (state.timer) { clearInterval(state.timer); state.timer = null; } }
function showLogin(msg) {
  stopTimer();
  $('#app').classList.add('hidden');
  $('#bootstrap').classList.add('hidden');
  $('#login').classList.remove('hidden');
  $('#login-error').textContent = msg || '';
  $('#login-password').value = '';
}
function showBootstrap() {
  stopTimer();
  $('#app').classList.add('hidden');
  $('#login').classList.add('hidden');
  $('#bootstrap').classList.remove('hidden');
  $('#bootstrap-password').value = '';
  $('#bootstrap-confirm').value = '';
  $('#bootstrap-error').textContent = '';
  $('#bootstrap-password').focus();
}
async function enter() {
  const me = await request('GET', '/auth/session');
  state.scope = 'admin';
  state.csrf = me.csrf;
  state.localRecovery = me.local_recovery;
  $('#whoami').textContent = me.name + ' (admin)';
  $('#login').classList.add('hidden');
  $('#app').classList.remove('hidden');
  go(state.tab);
}
function go(tab) {
  stopTimer();
  state.tab = tab;
  for (const b of document.querySelectorAll('#nav button')) b.classList.toggle('active', b.dataset.tab === tab);
  const main = clear($('#main'));
  const view = VIEWS[tab] || VIEWS.dashboard;
  view(main).catch((e) => { if (e.message !== '인증 필요') main.appendChild(h('div', { class: 'panel error', text: e.message })); });
}
function adminOnly(main) {
  if (state.scope === 'admin') return false;
  main.appendChild(h('div', { class: 'notice', text: '이 화면은 admin API 키가 필요합니다.' }));
  return true;
}

// ------------------------------------------------------------------ views
const VIEWS = {};

VIEWS.dashboard = async (main) => {
  async function render() {
    const s = await api('GET', '/status');
    clear(main).append(h('h2', { text: '대시보드' }),
      h('div', { class: 'cards' },
        [['Sources', s.sources], ['문서', s.documents], ['청크', s.chunks], ['스케줄', s.schedules], ['알림 채널', s.channels],
          ['디스크 여유(MB)', s.disk_free_mb]].map(([l, n]) => h('div', { class: 'card' }, h('div', { class: 'num', text: n }), h('div', { class: 'label', text: l })))),
      h('div', { class: 'panel' }, h('h3', { text: '작업 상태' }),
        h('div', { class: 'row' }, Object.entries(s.jobs).map(([k, v]) => h('span', {}, badge(k), ' ' + v)))),
      h('div', { class: 'panel' }, h('h3', { text: '최근 작업' }),
        table(['시작', 'Job', 'Source', '상태', '신규/수정/삭제/실패'], s.recent_jobs.map((j) => h('tr', {},
          h('td', { text: fmtTime(j.created_at) }), h('td', { class: 'mono', text: j.id }), h('td', { class: 'mono', text: j.source_id }),
          h('td', {}, badge(j.status)), h('td', { text: [j.stats.new, j.stats.updated, j.stats.deleted, j.stats.failed].map((x) => x || 0).join(' / ') }))))),
      h('p', { class: 'muted', text: '버전 ' + s.version + ' · 5초마다 자동 갱신' }));
  }
  await render();
  state.timer = setInterval(() => render().catch(() => {}), 5000);
};

VIEWS.sources = async (main) => {
  const [sources, creds, colls, settings] = await Promise.all([
    api('GET', '/sources'),
    state.scope === 'admin' ? api('GET', '/credentials') : [],
    api('GET', '/collections'),
    api('GET', '/settings'),
  ]);
  const result = h('div', {});
  const form = h('div', { class: 'panel' });
  const credOptions = [['', '(없음)']].concat(creds.map((c) => [c.id, c.label + ' · ' + c.kind + ' · ' + c.id]));
  const allowedRoots = settings.allowed_roots || [];

  function beginnerHelp() {
    const steps = [
      ['1. 자료 폴더 선택', '+ 새 자료 연결 → local_folder → “윈도우 탐색기에서 폴더 선택”을 누르고 원하는 폴더를 고릅니다. 전용 폴더를 새로 만들 필요는 없습니다.'],
      ['2. 자동 읽기 허용', '선택한 폴더는 Source 경로와 서버의 읽기 허용 목록에 동시에 등록됩니다. .env를 직접 편집하거나 서버를 재시작할 필요가 없습니다.'],
      ['3. Source 저장', '이름과 자료 묶음을 확인하고 저장합니다. 나머지 항목은 처음에는 기본값을 사용해도 됩니다.'],
      ['4. 확인 후 색인', '연결 테스트 → 미리보기로 파일 목록 확인 → 문제가 없을 때 지금 색인을 누릅니다. 드라이브 전체를 선택하면 시스템·개인 파일까지 포함될 수 있으니 제외 패턴을 확인하세요.'],
    ];
    return h('details', { id: 'source-help', class: 'panel help-panel', open: true },
      h('summary', { text: '처음 사용하는 방법 · 로컬 폴더 예시' }),
      h('div', { class: 'help-grid' }, steps.map(([title, text]) =>
        h('div', { class: 'help-item' }, h('strong', { text: title }), h('p', { text })) )),
      h('div', { class: 'allowed-roots' },
        h('strong', { text: '현재 서버가 읽도록 허용된 폴더' }),
        allowedRoots.length
          ? h('div', { class: 'help-code', text: allowedRoots.join('\n') })
          : h('div', { class: 'notice' },
              h('div', { text: '아직 선택한 폴더가 없습니다.' }),
              h('div', { class: 'muted', text: '+ 새 자료 연결에서 “윈도우 탐색기에서 폴더 선택”을 누르면 여기에 자동 등록됩니다.' }))));
  }

  function fieldHelp() {
    return h('details', { class: 'panel help-panel' }, h('summary', { text: '입력항목 도움말 · 뜻과 예시 보기' }),
      h('div', { class: 'help-grid' }, SOURCE_FIELD_HELP.map(([name, meaning, example]) =>
        h('div', { class: 'help-item' }, h('strong', { text: name }), h('p', { text: meaning }), h('div', { class: 'muted', text: example })))));
  }

  function show(title, data) {
    clear(result);
    if (data && data.ok === false && data.status === 'not_allowed') {
      const noRoots = String(data.message || '').includes('no allowed roots');
      result.append(h('div', { class: 'panel error-panel' },
        h('h3', { text: '연결 테스트 실패 · 폴더 읽기 권한 설정 필요' }),
        h('p', { text: noRoots
          ? 'Source는 저장됐지만 이 서버에서 사용자가 선택해 허용한 폴더가 아직 없습니다.'
          : '입력한 경로가 사용자가 선택한 읽기 허용 범위 밖에 있어 보안상 차단되었습니다.' }),
        h('ol', {},
          h('li', { text: '이 Source의 “수정”을 누릅니다.' }),
          h('li', { text: '유형을 local_folder로 두고 “윈도우 탐색기에서 폴더 선택”을 누릅니다.' }),
          h('li', { text: '원하는 폴더 또는 드라이브를 선택합니다. 별도 전용 폴더는 필요하지 않습니다.' }),
          h('li', { text: '저장한 뒤 연결 테스트를 다시 실행합니다.' })),
        h('p', { class: 'muted', text: '고급 설정명 LRH_ALLOWED_ROOTS는 내부적으로 자동 관리되므로 직접 편집할 필요가 없습니다.' }),
        h('p', { class: 'notice', text: 'D:\\ 같은 드라이브 전체를 선택하면 파일 수가 매우 많고 개인·시스템 자료가 섞일 수 있습니다. 미리보기와 제외 패턴을 꼭 확인하세요.' })));
      return;
    }
    clear(result).append(h('div', { class: 'panel' }, h('h3', { text: title }), out(data)));
  }

  function buildForm(src) {
    const s = src || { name: '', type: 'local_folder', enabled: true, collection: 'default', endpoint: '', credential_id: '', include: [], exclude: [],
      file_types: [], config: {}, provenance: { trust_level: 'general', verification_policy: 'basic', publisher: '', allowed_publishers: [], exclude_failed: false, deletion_policy: 'tombstone' }, schedule: null };
    const f = {
      name: h('input', { value: s.name, maxLength: 120 }), type: select(SOURCE_TYPES, s.type), collection: select(colls.map((c) => c.name), s.collection),
      endpoint: h('input', { value: s.endpoint }), credential: select(credOptions, s.credential_id || ''),
      file_types: h('input', { value: (s.file_types || []).join(','), placeholder: '비우면 기본 형식' }),
      include: h('textarea', { value: (s.include || []).join('\n'), placeholder: '예: **/*.md' }), exclude: h('textarea', { value: (s.exclude || []).join('\n') }),
      config: h('textarea', { value: pretty(s.config || {}) }), enabled: h('input', { type: 'checkbox', checked: s.enabled }),
      trust: select(TRUST, s.provenance.trust_level), policy: select(POLICIES, s.provenance.verification_policy),
      publisher: h('input', { value: s.provenance.publisher || '' }), allowed: h('input', { value: (s.provenance.allowed_publishers || []).join(',') }),
      excludeFailed: h('input', { type: 'checkbox', checked: !!s.provenance.exclude_failed }), deletion: select(['tombstone', 'keep', 'remove-after-grace-days', 'remove'], s.provenance.deletion_policy),
      grace: h('input', { type: 'number', min: 1, max: 365, value: s.provenance.grace_days || 7 }),
      interval: h('input', { type: 'number', min: 0, max: 3600, value: s.config.request_interval_seconds || 0 }),
      schedKind: select([['', '(없음)'], ['interval', 'interval'], ['cron', 'cron']], s.schedule ? s.schedule.kind : ''),
      schedExpr: h('input', { value: s.schedule ? s.schedule.expr : '', placeholder: '30m / 6h / 0 2 * * *' }),
    };
    const help = h('div', { class: 'hint type-help' });
    const examplePreview = h('div', { class: 'example-preview' });
    const rootNote = h('div', { class: allowedRoots.length ? 'notice' : 'error-box' });
    const pickerButton = h('button', { type: 'button', class: 'primary', text: '윈도우 탐색기에서 폴더 선택' });
    const pickerRow = h('div', { class: 'picker-row' }, pickerButton,
      h('span', { class: 'muted', text: '선택한 폴더를 경로에 입력하고 읽기 허용 목록에도 자동 저장합니다.' }));
    const endpointControl = h('div', { class: 'endpoint-control' }, f.endpoint, pickerRow);
    const exampleNames = { local_folder: '로컬 문서', public_web: '공개 웹 문서', authenticated_web: '로그인 웹 문서', webdav: 'WebDAV 문서', ftp: '파일 서버 문서', google_drive: 'Google Drive 문서', email: '업무 메일', sql: '데이터베이스 문서' };
    async function chooseFolder() {
      pickerButton.disabled = true;
      pickerButton.textContent = 'Windows 폴더 선택창을 기다리는 중…';
      try {
        const response = await act(() => api('POST', '/local-folders/pick', { initial: f.endpoint.value.trim() || null }));
        if (!response) return;
        if (response.cancelled) { toast('폴더 선택을 취소했습니다. 설정은 바뀌지 않았습니다.'); return; }
        f.endpoint.value = response.path;
        allowedRoots.splice(0, allowedRoots.length, ...(response.allowed_roots || []));
        refreshTypeHelp();
        const driveRoot = /^[A-Za-z]:[\\\\/]?$/.test(response.path);
        toast(driveRoot
          ? '드라이브 전체를 선택했습니다. 파일 수와 제외 패턴을 꼭 확인하세요.'
          : '폴더 선택 및 읽기 허용을 완료했습니다.', driveRoot ? 'err' : 'ok');
      } finally {
        pickerButton.disabled = false;
        pickerButton.textContent = '윈도우 탐색기에서 폴더 선택';
      }
    }
    pickerButton.addEventListener('click', chooseFolder);
    function refreshTypeHelp() {
      const ex = SOURCE_EXAMPLES[f.type.value];
      help.textContent = TYPE_HELP[f.type.value];
      f.endpoint.placeholder = ex.endpoint;
      const isLocal = f.type.value === 'local_folder';
      rootNote.classList.toggle('hidden', !isLocal);
      pickerRow.classList.toggle('hidden', !isLocal);
      rootNote.className = (allowedRoots.length ? 'notice' : 'error-box') + (isLocal ? '' : ' hidden');
      clear(rootNote).append(
        h('strong', { text: allowedRoots.length ? '현재 읽기 허용된 폴더' : '폴더를 선택해 주세요' }),
        h('div', { text: allowedRoots.length ? allowedRoots.join(', ') : '아래 “윈도우 탐색기에서 폴더 선택”을 누르면 경로와 읽기 권한이 함께 설정됩니다.' }));
      clear(examplePreview).append(
        h('strong', { text: '선택한 유형의 예시' }),
        h('div', { class: 'help-code', text: 'Endpoint: ' + ex.endpoint + '\n파일 형식: ' + (ex.file_types || '(해당 없음)') + '\nconfig:\n' + pretty(ex.config) }));
    }
    function applyExample() {
      const ex = SOURCE_EXAMPLES[f.type.value];
      if (!f.name.value.trim()) f.name.value = exampleNames[f.type.value];
      f.endpoint.value = ex.endpoint;
      f.file_types.value = ex.file_types;
      f.include.value = ex.include;
      f.exclude.value = ex.exclude;
      f.config.value = pretty(ex.config);
      help.textContent = TYPE_HELP[f.type.value] + ' 예시가 입력되었습니다. 실제 주소·경로·ID로 바꾼 뒤 저장하세요.';
    }
    f.type.addEventListener('change', refreshTypeHelp);
    refreshTypeHelp();
    async function save() {
      let config;
      try { config = JSON.parse(f.config.value || '{}'); } catch (e) { toast('config JSON 형식 오류: ' + e.message, 'err'); return; }
      config.request_interval_seconds = Number(f.interval.value || 0);
      const body = {
        name: f.name.value.trim(), type: f.type.value, collection: f.collection.value, endpoint: f.endpoint.value.trim(),
        credential_id: f.credential.value || null, enabled: f.enabled.checked, include: lines(f.include.value), exclude: lines(f.exclude.value),
        config, provenance: { trust_level: f.trust.value, verification_policy: f.policy.value, publisher: f.publisher.value.trim(),
          allowed_publishers: f.allowed.value.split(',').map((x) => x.trim()).filter(Boolean), exclude_failed: f.excludeFailed.checked, deletion_policy: f.deletion.value, grace_days: Number(f.grace.value) },
        schedule: f.schedKind.value ? { kind: f.schedKind.value, expr: f.schedExpr.value.trim() } : null,
      };
      const ft = f.file_types.value.split(',').map((x) => x.trim()).filter(Boolean);
      if (ft.length) body.file_types = ft;
      const r = await act(() => (src ? api('PATCH', '/sources/' + src.id, body) : api('POST', '/sources', body)), '저장했습니다.');
      if (r) { if (r.warnings && r.warnings.length) toast(r.warnings.join(' / '), 'err'); go('sources'); }
    }
    clear(form).append(h('h3', { text: src ? 'Source 수정: ' + src.name : '새 Source' }),
      h('p', { class: 'muted', text: '잘 모르겠으면 유형을 고른 뒤 예시 채우기를 누르세요. 예시는 저장되지 않으며 실제 경로·주소로 바꿔야 합니다.' }),
      h('div', { class: 'row' }, h('button', { type: 'button', text: '예시 채우기', onclick: applyExample })),
      rootNote,
      h('div', { class: 'grid2' },
        field('이름', f.name, '목록에 표시할 이름 · 예: 회사 기술문서'),
        field('유형', f.type, '자료 위치에 맞는 연결 방식을 선택'),
        field('Collection', f.collection, '검색 자료 묶음 · 처음에는 default 권장'),
        field('경로 / 주소 (Endpoint)', endpointControl, '로컬 폴더는 탐색기 버튼 사용 권장 · 직접 입력 예: D:\\Documents · 웹 예: https://docs.example.com/'),
        field('자격증명 (참조만 저장)', f.credential, '비밀번호/토큰은 Credentials 탭에서 등록합니다. 여기에 직접 입력하지 마세요.'),
        field('파일 형식', f.file_types, '쉼표 구분 · 예: pdf,docx,pptx,xlsx,txt,md'),
        field('포함 패턴 (줄 단위)', f.include, '예: **/* 또는 **/*.pdf'),
        field('제외 패턴 (줄 단위)', f.exclude, '예: **/~$* 또는 **/.git/**'),
        field('신뢰 수준', f.trust, 'general=일반 자료 · official=공식 원문 · blocked=검색 제외'),
        field('검증 정책', f.policy, 'basic=기본 확인(권장) · strict=엄격 · off=확인 안 함'),
        field('게시자(publisher)', f.publisher, '출처 기관/작성자 · 모르면 비워도 됨'),
        field('허용 게시자(쉼표)', f.allowed, 'strict/corroborated 정책에서 허용할 게시자 목록'),
        field('삭제 정책', f.deletion, 'tombstone=삭제 후보 표시(권장) · keep=계속 보존'),
        field('삭제 유예 (일)', f.grace, '원본에서 사라진 뒤 실제 제거까지 기다릴 기간'),
        field('요청 간격 (초)', f.interval, '웹/서버 요청 사이 대기 시간 · 로컬 폴더는 0'),
        field('스케줄 종류', f.schedKind, '없음=수동 실행 · interval=주기 · cron=시간표'),
        field('스케줄 식', f.schedExpr, '예: 30m, 6h, 0 2 * * *'),
        h('div', { class: 'field' }, h('label', {}, f.enabled, ' 사용'), h('div', { class: 'hint', text: '해제하면 이 Source의 자동/수동 색인을 중지합니다.' }), h('label', {}, f.excludeFailed, ' strict 검증 실패 문서 제외')),
        field('config (JSON, 비밀값 금지)', f.config, '유형별 고급 옵션 · 모르면 {} 또는 예시 채우기 사용', true)),
      help, examplePreview,
      h('div', { class: 'row' }, h('button', { class: 'primary', text: '저장', onclick: save }),
        src ? h('button', { text: '취소', onclick: () => go('sources') }) : null));
    form.scrollIntoView && form.scrollIntoView({ block: 'nearest' });
  }

  const rows = sources.map((s) => {
    const btn = (label, fn, cls) => h('button', { text: label, class: cls || '', onclick: fn });
    return h('tr', {},
      h('td', {}, h('strong', { text: s.name }), h('div', { class: 'muted mono', text: s.id })),
      h('td', { text: s.type }), h('td', { text: s.collection }), h('td', { class: 'mono', text: s.endpoint }),
      h('td', {}, badge(s.provenance.trust_level, s.provenance.trust_level === 'blocked' ? 'err' : 'mute'), ' ', badge(s.provenance.verification_policy)),
      h('td', {}, s.enabled ? badge('사용', 'ok') : badge('중지', 'mute'), s.last_status ? [' ', badge(s.last_status)] : null,
        (s.warnings || []).map((w) => h('div', { class: 'muted', text: '! ' + w }))),
      h('td', {}, h('div', { class: 'row' },
        state.scope === 'admin' ? [
          btn('연결 테스트', async () => show('연결 테스트: ' + s.name, await act(() => api('POST', '/sources/' + s.id + '/test')) || {})),
          btn('미리보기', async () => show('미리보기: ' + s.name, await act(() => api('POST', '/sources/' + s.id + '/preview', { limit: 20 })) || {})),
          btn('출처 검증', async () => show('출처 검증(샘플): ' + s.name, await act(() => api('POST', '/sources/' + s.id + '/verify', { limit: 5 })) || {})),
          btn('지금 색인', async () => { const r = await act(() => api('POST', '/sources/' + s.id + '/index'), '색인 작업을 시작했습니다.'); if (r?.jobs.length) { state.focusJob = r.jobs[0].id; go('jobs'); } else if (r) toast('소스 인증 상태를 확인하세요.', 'err'); }, 'primary'),
          s.type === 'authenticated_web' ? [
            btn('로그인 상태', async () => show('로그인 상태', await act(() => api('GET', '/sources/' + s.id + '/login-status')) || {})),
            btn('로그인 시작', async () => show('로그인 시작', await act(() => api('POST', '/sources/' + s.id + '/login/start')) || {})),
            btn('로그인 완료 표시', async () => show('로그인 완료', await act(() => api('POST', '/sources/' + s.id + '/login/complete')) || {})),
          ] : null,
          btn('전체 재색인', async () => {
            if (!confirm('모든 문서의 임베딩을 다시 생성합니다. 계속할까요?')) return;
            const r = await act(() => api('POST', '/sources/' + s.id + '/index', { full_reindex: true, confirm: 'REINDEX' }));
            if (r?.jobs.length) { state.focusJob = r.jobs[0].id; go('jobs'); }
          }),
          btn('삭제 후보', async () => {
            const path = '/sources/' + s.id + '/deletion-candidates';
            const items = await act(() => api('GET', path));
            if (!items) return;
            const rows = items.map((d) => h('tr', {}, h('td', { text: d.location }),
              h('td', { text: fmtTime(d.missing_since) }), h('td', {}, d.retained ? '보존 중' : btn('보존', async () => {
                await act(() => api('POST', path + '/' + d.id + '/retain'), '삭제 후보를 보존했습니다.');
                go('sources');
              }))));
            clear(result).append(h('div', { class: 'panel' }, h('h3', { text: '삭제 후보 · ' + s.name }),
              table(['문서', '누락 확인', '보존'], rows)));
          }),
          btn('수정', () => buildForm(s)),
          btn('삭제', async () => { if (confirm(s.name + ' 및 색인된 데이터를 삭제할까요?')) { await act(() => api('DELETE', '/sources/' + s.id), '삭제했습니다.'); go('sources'); } }, 'danger'),
        ] : null)));
  });
  main.append(h('h2', { text: '자료 연결 (Sources)' }),
    beginnerHelp(), fieldHelp(),
    h('div', { class: 'notice', text: '출처 검증은 문서의 출처(원본 위치, 접근성, 메타데이터, 해시)를 확인하는 기능이며, 내용이 사실임을 보증하지 않습니다.' }),
    h('div', { class: 'panel' }, table(['이름', '유형', '자료 묶음', '경로 / 주소', '신뢰/검증', '상태', '작업'], rows)),
    state.scope === 'admin' ? h('div', { class: 'row' }, h('button', { class: 'primary', text: '+ 새 자료 연결', onclick: () => buildForm(null) })) : null,
    form, result);
};

VIEWS.collections = async (main) => {
  const colls = await api('GET', '/collections');
  const name = h('input', { placeholder: '이름 (영문/숫자/._-)' });
  const desc = h('input', { placeholder: '설명' });
  main.append(h('h2', { text: 'Collections' }),
    h('div', { class: 'panel' }, table(['이름', '설명', 'Sources', '문서', '청크', ''], colls.map((c) => h('tr', {},
      h('td', { text: c.name }), h('td', { text: c.description }), h('td', { text: c.sources }), h('td', { text: c.documents }), h('td', { text: c.chunks }),
      h('td', {}, state.scope === 'admin' && c.name !== 'default' ? h('button', { class: 'danger', text: '삭제', onclick: async () => {
        await act(() => api('DELETE', '/collections/' + encodeURIComponent(c.name)), '삭제했습니다.'); go('collections'); } }) : null))))),
    state.scope === 'admin' ? h('div', { class: 'panel' }, h('h3', { text: '새 Collection' }), h('div', { class: 'grid2' }, field('이름', name), field('설명', desc)),
      h('button', { class: 'primary', text: '만들기', onclick: async () => { await act(() => api('POST', '/collections', { name: name.value.trim(), description: desc.value }), '만들었습니다.'); go('collections'); } })) : null);
};

VIEWS.jobs = async (main) => {
  const sources = await api('GET', '/sources');
  const srcName = Object.fromEntries(sources.map((s) => [s.id, s.name]));
  const statusSel = select([['', '전체 상태'], 'queued', 'running', 'succeeded', 'partial', 'failed', 'cancelled'], '');
  const srcSel = select([['', '전체 Source']].concat(sources.map((s) => [s.id, s.name])), '');
  const list = h('div', {});
  const detail = h('div', {});
  let sinceId = 0;
  let openJob = null;

  async function loadList() {
    const q = new URLSearchParams();
    if (statusSel.value) q.set('status', statusSel.value);
    if (srcSel.value) q.set('source_id', srcSel.value);
    const jobs = await api('GET', '/jobs?' + q.toString());
    clear(list).append(table(['생성', 'Job', 'Source', '상태', '통계', ''], jobs.map((j) => h('tr', {},
      h('td', { text: fmtTime(j.created_at) }), h('td', { class: 'mono', text: j.id }), h('td', { text: srcName[j.source_id] || j.source_id }),
      h('td', {}, badge(j.status)), h('td', { text: ['discovered', 'new', 'updated', 'unchanged', 'deleted', 'failed', 'chunks'].map((k) => k + ' ' + (j.stats[k] || 0)).join(' · ') }),
      h('td', {}, h('button', { text: '상세', onclick: () => openDetail(j.id) }))))));
  }

  async function openDetail(id) {
    openJob = id; sinceId = 0;
    const levelSel = select([['', '전체 레벨'], 'info', 'warning', 'error'], '');
    const stageSel = select([['', '전체 단계'], 'discover', 'fetch', 'parse', 'normalize', 'provenance', 'hash', 'chunk', 'index', 'disk', 'cancel'], '');
    const logBox = h('pre', { class: 'out' });
    const head = h('div', {});
    const failedBox = h('div', {});
    async function refresh(reset) {
      const job = await api('GET', '/jobs/' + id);
      if (reset) { logBox.textContent = ''; sinceId = 0; }
      const q = new URLSearchParams({ since_id: String(sinceId) });
      if (levelSel.value) q.set('level', levelSel.value);
      if (stageSel.value) q.set('stage', stageSel.value);
      const ev = await api('GET', '/jobs/' + id + '/events?' + q.toString());
      if (ev.events.length) {
        logBox.textContent += ev.events.map((e) => new Date(e.ts * 1000).toLocaleTimeString('ko-KR') + ' [' + e.level.toUpperCase() + '] ' + e.stage + ' ' + e.message + (e.location ? '  <' + e.location + '>' : '')).join('\n') + '\n';
        logBox.scrollTop = logBox.scrollHeight;
      }
      sinceId = ev.last_id;
      clear(head).append(h('h3', { text: 'Job ' + job.id }), h('div', { class: 'row' }, badge(job.status), h('span', { class: 'muted', text: '트리거: ' + job.trigger }),
        job.error ? h('span', { class: 'error', text: job.error }) : null), out(job.stats),
        h('div', { class: 'row' },
          state.scope === 'admin' && (job.status === 'queued' || job.status === 'running') ? h('button', { class: 'danger', text: '취소', onclick: async () => { await act(() => api('POST', '/jobs/' + id + '/cancel'), '취소를 요청했습니다.'); refresh(false); } }) : null,
          state.scope === 'admin' && job.stats.failed ? h('button', { text: '실패 문서 재시도', onclick: async () => { const r = await act(() => api('POST', '/jobs/' + id + '/retry'), '재시도 작업을 만들었습니다.'); if (r && r.jobs.length) { loadList(); openDetail(r.jobs[0].id); } } }) : null));
      const failed = await api('GET', '/jobs/' + id + '/failed');
      clear(failedBox).append(failed.length ? h('div', {}, h('h3', { text: '실패한 문서' }), table(['위치', '오류', '해결'], failed.map((f) => h('tr', {}, h('td', { class: 'mono', text: f.location }), h('td', { text: f.error }), h('td', { text: f.resolved ? '해결됨' : '미해결' }))))) : null);
      return job.status;
    }
    clear(detail).append(h('div', { class: 'panel' }, head, h('div', { class: 'row' }, levelSel, stageSel, h('button', { text: '필터 적용', onclick: () => refresh(true) })), logBox, failedBox));
    stopTimer();
    const tick = async () => { try { const st = await refresh(false); if (st !== 'queued' && st !== 'running') { stopTimer(); } } catch (e) { stopTimer(); } };
    await refresh(true);
    state.timer = setInterval(tick, 2000);
  }

  statusSel.addEventListener('change', loadList); srcSel.addEventListener('change', loadList);
  main.append(h('h2', { text: 'Jobs' }), h('div', { class: 'row' }, statusSel, srcSel, h('button', { text: '새로고침', onclick: loadList }),
    state.scope === 'admin' ? h('button', { class: 'primary', text: '전체 색인 실행', onclick: async () => { await act(() => api('POST', '/index', {}), '전체 색인 작업을 시작했습니다.'); loadList(); } }) : null),
    h('div', { class: 'panel' }, list), detail);
  await loadList();
  if (state.focusJob) { const id = state.focusJob; state.focusJob = null; await openDetail(id); }
};

VIEWS.search = async (main) => {
  const [colls, sources] = await Promise.all([api('GET', '/collections'), api('GET', '/sources')]);
  const q = h('input', { placeholder: '검색어를 입력하세요', autofocus: true });
  const mode = select([['hybrid', 'hybrid (기본)'], ['keyword', 'keyword (BM25/FTS5)'], ['similarity', 'similarity (벡터)']], 'hybrid');
  const topk = h('input', { type: 'number', value: 5, min: 1, max: 100 });
  const coll = select([['', '전체 Collection']].concat(colls.map((c) => [c.name, c.name])), '');
  const src = select([['', '전체 Source']].concat(sources.map((s) => [s.id, s.name])), '');
  const trust = select([['', '신뢰 수준 제한 없음'], ['official', 'official 이상'], ['approved', 'approved 이상'], ['general', 'general 이상']], '');
  const ver = select([['', '검증 상태 전체'], ['verified', 'verified만'], ['verified,partial', 'verified + partial'], ['private', 'private만']], '');
  const noFail = h('input', { type: 'checkbox' });
  const results = h('div', {});

  async function run() {
    if (!q.value.trim()) { toast('검색어를 입력하세요.', 'err'); return; }
    const p = new URLSearchParams({ q: q.value, mode: mode.value, top_k: String(parseInt(topk.value, 10) || 5) });
    if (coll.value) p.set('collection', coll.value);
    if (src.value) p.append('source_id', src.value);
    if (trust.value) p.set('min_trust', trust.value);
    if (ver.value) ver.value.split(',').forEach((v) => p.append('verification', v));
    if (noFail.checked) p.set('exclude_failed', 'true');
    const r = await act(() => api('GET', '/search?' + p.toString()));
    if (!r) return;
    clear(results).append(h('p', { class: 'muted', text: r.count + '건 · 모드 ' + r.mode }),
      r.results.length ? r.results.map((x, i) => {
        const c = x.citation;
        return h('div', { class: 'result' },
          h('div', {}, h('strong', { text: (i + 1) + '. ' + (c.title || '(제목 없음)') }), ' ', badge(c.verification_status, STATUS_KIND[c.verification_status] || 'mute'), ' ', badge(c.trust_level)),
          h('div', { text: x.text.length > 700 ? x.text.slice(0, 700) + ' …' : x.text }),
          h('div', { class: 'meta', text: '출처: ' + (c.source_name || c.source_id) + ' · 위치: ' + c.location + (c.page_section ? ' · 섹션: ' + c.page_section : '') }),
          h('div', { class: 'meta', text: '수집 ' + fmtTime(c.collected_at) + ' · 수정 ' + fmtTime(c.modified_at) + ' · sha256 ' + (c.content_hash || '').slice(0, 12) + ' · chunk ' + c.chunk_id }),
          h('div', { class: 'meta', text: '점수 ' + pretty(x.scores).replace(/\s+/g, ' ') }));
      }) : h('p', { class: 'muted', text: '결과가 없습니다.' }));
  }
  q.addEventListener('keydown', (e) => { if (e.key === 'Enter') run(); });
  main.append(h('h2', { text: 'Search Lab' }),
    h('div', { class: 'notice', text: '인용(citation)의 verified 는 "출처 검증 통과"를 뜻하며 내용이 사실이라는 보증이 아닙니다.' }),
    h('div', { class: 'panel' }, h('div', { class: 'grid2' }, field('검색어', q, null, true), field('모드', mode), field('결과 수', topk), field('Collection', coll), field('Source', src), field('신뢰 수준', trust), field('검증 상태', ver),
      h('div', { class: 'field' }, h('label', {}, noFail, ' 검증 실패 문서 제외'))), h('button', { class: 'primary', text: '검색', onclick: run })), results);
};

VIEWS.schedules = async (main) => {
  const [list, sources] = await Promise.all([api('GET', '/schedules'), api('GET', '/sources')]);
  const sourceNames = Object.fromEntries(sources.map((s) => [s.id, s.name]));
  const editor = h('div', { class: 'panel' });
  const rules = [['daily', '매일'], ['weekly', '요일 지정'], ['interval', '간격'], ['manual', '수동'], ['cron', 'Cron']];
  function edit(row = {}) {
    const name = h('input', { value: row.name || '' });
    const kind = select(rules, row.kind || 'daily');
    const source = select([['', '사용 중인 모든 소스']].concat(sources.map((s) => [s.id, s.name])), row.source_id || '');
    const expr = h('input', { value: row.expr || '', placeholder: '30m 또는 0 2 * * *' });
    const time = h('input', { type: 'time', value: row.start_at || '02:00' });
    const timezone = h('input', { value: row.timezone || 'local', placeholder: 'local 또는 Asia/Seoul' });
    const days = ['일', '월', '화', '수', '목', '금', '토'].map((d, i) =>
      [d, h('input', { type: 'checkbox', checked: (row.days || []).includes(i) })]);
    const limits = [['max_run_minutes', '최대 작업시간 (분)', 60], ['max_documents', '최대 문서', 500],
      ['max_bytes', '최대 바이트', ''], ['max_chunks', '최대 청크', '']].map(([key, label, value]) =>
      [key, label, h('input', { type: 'number', min: 1, value: row[key] === null ? '' : (row[key] ?? value) })]);
    const allowed = h('input', { value: row.allowed_window || '', placeholder: '02:00-05:00' });
    const quiet = h('input', { value: row.quiet_hours || '', placeholder: '23:00-01:00' });
    const resume = select([['all', '남은 큐 모두'], ['failed', '이전 실패만']], row.resume_mode || 'all');
    const dayFields = h('div', { class: 'row' }, days.map(([d, input]) => h('label', {}, input, d)));
    const exprField = field('간격 또는 Cron 식', expr);
    const timeField = field('시작 시각', time);
    const timing = () => {
      dayFields.classList.toggle('hidden', kind.value !== 'weekly');
      exprField.classList.toggle('hidden', !['interval', 'cron'].includes(kind.value));
      timeField.classList.toggle('hidden', !['daily', 'weekly'].includes(kind.value));
    };
    kind.addEventListener('change', timing);
    timing();
    clear(editor).append(h('h3', { text: row.id ? '스케줄 수정' : '새 스케줄' }),
      h('div', { class: 'grid2' }, field('이름', name), field('대상', source), field('방식', kind), field('시간대', timezone),
        timeField, dayFields, exprField, limits.map(([, label, input]) => field(label, input)),
        field('허용 시간대', allowed), field('작업 금지 시간', quiet), field('재개 방식', resume)),
      h('button', { class: 'primary', text: '저장', onclick: async () => {
        const body = { name: name.value.trim(), kind: kind.value, expr: expr.value.trim(), source_id: source.value || null,
          timezone: timezone.value.trim(), start_at: time.value, days: days.flatMap(([, x], i) => x.checked ? [i] : []),
          allowed_window: allowed.value.trim(), quiet_hours: quiet.value.trim(), resume_mode: resume.value,
          ...Object.fromEntries(limits.map(([key,, x]) => [key, x.value ? Number(x.value) : null])) };
        if (await act(() => api(row.id ? 'PATCH' : 'POST', '/schedules' + (row.id ? '/' + row.id : ''), body), '저장했습니다.')) go('schedules');
      } }));
  }
  const rows = list.map((s) => h('tr', {}, h('td', { text: s.name }),
    h('td', { text: s.source_id ? sourceNames[s.source_id] : '전체' }), h('td', { text: s.kind + ' ' + (s.start_at || s.expr || '') }),
    h('td', { text: s.timezone || 'local' }), h('td', { text: fmtTime(s.next_run) }),
    h('td', {}, h('div', { class: 'row' },
      h('button', { text: '수정', onclick: () => edit(s) }),
      h('button', { text: '실행', onclick: async () => {
        const r = await act(() => api('POST', '/schedules/' + s.id + '/run'));
        if (r) toast(r.skipped ? '실행 조건을 확인하세요.' : '작업이 대기열에 추가됐습니다.', 'ok');
      } }),
      h('button', { text: s.enabled ? '중지' : '사용', onclick: async () => {
        await act(() => api('PATCH', '/schedules/' + s.id, { enabled: !s.enabled })); go('schedules');
      } }),
      h('button', { class: 'danger', text: '삭제', onclick: async () => {
        await act(() => api('DELETE', '/schedules/' + s.id), '삭제했습니다.'); go('schedules');
      } })))));
  main.append(h('h2', { text: 'Schedules' }), h('div', { class: 'panel' },
    table(['이름', '대상', '방식', '시간대', '다음 실행', '작업'], rows)), editor);
  edit();
};

VIEWS.notifications = async (main) => {
  if (adminOnly(main)) return;
  const [channels, creds, log] = await Promise.all([api('GET', '/channels'), api('GET', '/credentials'), api('GET', '/notifications/log?limit=50')]);
  const credOpt = [['', '(없음)']].concat(creds.map((c) => [c.id, c.label + ' · ' + c.id]));
  const f = { name: h('input'), type: select(['webhook', 'email', 'telegram'], 'webhook'), url: h('input', { placeholder: 'https://...' }),
    bearer: select(credOpt, ''), hmac: select(credOpt, ''), cred: select(credOpt, ''), chat: h('input', { placeholder: 'Telegram chat_id' }),
    host: h('input'), port: h('input', { type: 'number', value: 587 }), sec: select(['starttls', 'ssl', 'none'], 'starttls'), from: h('input'), to: h('input', { placeholder: 'a@x.com,b@y.com' }),
    minSev: select(['info', 'warning', 'error'], 'info'), cooldown: h('input', { type: 'number', value: 900 }), rate: h('input', { type: 'number', value: 30 }), retries: h('input', { type: 'number', value: 2 }) };
  const trig = EVENT_TYPES.map((t) => ({ t, box: h('input', { type: 'checkbox', checked: ['failed', 'partial', 'auth_expired', 'disk_low', 'verification_failed', 'recovered'].includes(t) }) }));
  const result = h('div', {});
  async function create() {
    const type = f.type.value;
    let config; let credential_id = null;
    if (type === 'webhook') { config = { url: f.url.value.trim() }; if (f.bearer.value) config.bearer_credential_id = f.bearer.value; if (f.hmac.value) config.hmac_credential_id = f.hmac.value; }
    else if (type === 'email') { config = { host: f.host.value.trim(), port: parseInt(f.port.value, 10) || 587, security: f.sec.value, from: f.from.value.trim(), to: f.to.value.split(',').map((x) => x.trim()).filter(Boolean) }; credential_id = f.cred.value || null; }
    else { config = { chat_id: f.chat.value.trim() }; credential_id = f.cred.value || null; }
    const r = await act(() => api('POST', '/channels', { name: f.name.value.trim(), type, config, credential_id, min_severity: f.minSev.value,
      cooldown_sec: parseInt(f.cooldown.value, 10), rate_limit_per_hour: parseInt(f.rate.value, 10), retries: parseInt(f.retries.value, 10),
      triggers: trig.filter((x) => x.box.checked).map((x) => x.t) }), '채널을 만들었습니다.');
    if (r) go('notifications');
  }
  main.append(h('h2', { text: 'Notifications' }),
    h('div', { class: 'notice', text: '알림에는 작업 상태와 건수만 포함됩니다. 비밀값, 문서 원문, 이메일 내용은 전송하지 않습니다. 같은 오류는 쿨다운 동안 묶이고, 복구되면 복구 알림을 보냅니다.' }),
    h('div', { class: 'panel' }, h('h3', { text: '채널' }), table(['이름', '유형', '트리거', '최소 심각도', '쿨다운/한도/재시도', ''], channels.map((c) => h('tr', {},
      h('td', {}, c.name, c.enabled ? null : [' ', badge('중지', 'mute')], (c.warnings || []).map((w) => h('div', { class: 'muted', text: '! ' + w }))), h('td', { text: c.type }), h('td', { text: c.triggers.join(', ') }),
      h('td', { text: c.min_severity }), h('td', { text: c.cooldown_sec + 's / ' + c.rate_limit_per_hour + '/h / ' + c.retries }),
      h('td', {}, h('div', { class: 'row' },
        h('button', { text: '테스트(dry-run)', onclick: async () => clear(result).append(h('div', { class: 'panel' }, h('h3', { text: 'dry-run: ' + c.name }), out(await act(() => api('POST', '/channels/' + c.id + '/test', { dry_run: true })) || {}))) }),
        h('button', { text: '실제 전송 테스트', onclick: async () => { const r = await act(() => api('POST', '/channels/' + c.id + '/test', { dry_run: false })); if (r) toast('결과: ' + r.status, r.status === 'sent' ? 'ok' : 'err'); } }),
        h('button', { class: 'danger', text: '삭제', onclick: async () => { await act(() => api('DELETE', '/channels/' + c.id), '삭제했습니다.'); go('notifications'); } })))))), result),
    h('div', { class: 'panel' }, h('h3', { text: '새 채널' }), h('div', { class: 'grid2' },
      field('이름', f.name), field('유형', f.type), field('Webhook URL', f.url, 'HTTPS 권장'), field('Bearer 자격증명', f.bearer), field('HMAC 서명 자격증명', f.hmac),
      field('이메일/Telegram 자격증명', f.cred, 'SMTP: username/password JSON · Telegram: 봇 토큰'), field('Telegram chat_id', f.chat),
      field('SMTP 호스트', f.host), field('SMTP 포트', f.port), field('SMTP 보안', f.sec), field('보내는 사람', f.from), field('받는 사람(쉼표)', f.to),
      field('최소 심각도', f.minSev), field('쿨다운(초)', f.cooldown), field('시간당 한도', f.rate), field('재시도 횟수', f.retries),
      h('div', { class: 'field wide' }, h('label', { text: '트리거' }), h('div', { class: 'row' }, trig.map((x) => h('label', {}, x.box, ' ' + x.t))))),
      h('button', { class: 'primary', text: '채널 만들기', onclick: create })),
    h('div', { class: 'panel' }, h('h3', { text: '최근 알림 기록' }), table(['시각', '채널', '이벤트', '상태', '시도', '비고'], log.map((r) => h('tr', {},
      h('td', { text: fmtTime(r.ts) }), h('td', { class: 'mono', text: r.channel_id }), h('td', { text: r.event + ' / ' + r.severity }), h('td', {}, badge(r.status, r.status === 'sent' || r.status === 'test_sent' ? 'ok' : r.status === 'failed' ? 'err' : 'mute')),
      h('td', { text: r.attempts }), h('td', { text: r.detail || '' }))))));
};

VIEWS.credentials = async (main) => {
  if (adminOnly(main)) return;
  const creds = await api('GET', '/credentials');
  const label = h('input', { maxLength: 80 });
  const kind = select(['password', 'token', 'basic', 'bearer', 'oauth', 'dsn', 'secret'], 'token');
  const value = h('input', { type: 'password', autocomplete: 'new-password', spellcheck: false });
  const hint = h('div', { class: 'hint', text: 'basic: {"username":"..","password":".."} JSON · oauth: {"access_token":"..","refresh_token":".."} JSON · dsn: sqlite:///C:/path/db.sqlite3' });
  async function create() {
    const secret = value.value;
    const r = await act(() => api('POST', '/credentials', { label: label.value.trim(), kind: kind.value, value: secret }), '저장했습니다. 값은 다시 표시되지 않습니다.');
    value.value = '';
    label.value = '';
    if (r) go('credentials');
  }
  main.append(h('h2', { text: 'Credentials' }),
    h('div', { class: 'notice', text: '비밀값은 쓰기 전용입니다. 저장 후에는 서버도 화면도 값을 다시 보여주지 않으며, 교체(rotate)만 가능합니다. DB에는 credential id만 저장됩니다.' }),
    h('div', { class: 'panel' }, table(['ID', '라벨', '종류', '값', '생성', ''], creds.map((c) => {
      const rotate = h('input', { type: 'password', autocomplete: 'new-password', placeholder: '새 값', spellcheck: false });
      return h('tr', {}, h('td', { class: 'mono', text: c.id }), h('td', { text: c.label }), h('td', { text: c.kind }), h('td', { class: 'muted', text: c.has_value ? '저장됨 (표시되지 않음)' : '없음' }), h('td', { text: fmtTime(c.created_at) }),
        h('td', {}, h('div', { class: 'row' }, rotate,
          h('button', { text: '교체', onclick: async () => { const nv = rotate.value; await act(() => api('PUT', '/credentials/' + c.id, { value: nv }), '교체했습니다.'); rotate.value = ''; } }),
          h('button', { class: 'danger', text: '삭제', onclick: async () => { await act(() => api('DELETE', '/credentials/' + c.id), '삭제했습니다.'); go('credentials'); } }))));
    }))),
    h('div', { class: 'panel' }, h('h3', { text: '새 자격증명' }), h('div', { class: 'grid2' }, field('라벨', label), field('종류', kind), field('값 (쓰기 전용)', value, null, true)), hint,
      h('div', { class: 'row' }, h('button', { class: 'primary', text: '저장', onclick: create }))));
};

VIEWS.help = async (main) => {
  const termRows = [
    ['이름', '이 연결을 구분하는 화면용 이름', '회사 기술문서'],
    ['유형', '자료가 있는 곳과 연결 방법', 'PC 폴더는 local_folder'],
    ['자료 묶음 (Collection)', '검색 범위를 나누는 논리적 서랍', '처음에는 default'],
    ['경로 / 주소 (Endpoint)', '실제로 읽을 폴더·URL·서버 주소', '탐색기로 고른 D:\\Documents'],
    ['자격증명 (Credential)', '비밀번호·토큰을 별도 보관한 항목의 참조', '로컬 폴더는 보통 없음'],
    ['파일 형식', '수집할 확장자', 'pdf,docx,xlsx,txt,md'],
    ['포함 패턴', '수집할 파일 이름 규칙', '**/* = 하위 폴더의 모든 파일'],
    ['제외 패턴', '건너뛸 파일·폴더 규칙', '**/.git/**, **/node_modules/**'],
    ['사용', '이 Source의 색인 실행 가능 여부', '끄면 자동·수동 색인 모두 중지'],
    ['고급 설정 (config JSON)', '유형마다 필요한 추가 옵션', '모르면 {} 또는 예시 채우기'],
  ];
  const trustRows = [
    ['official · 공식', '기관이나 회사가 직접 관리하는 공식 원문', '사내 승인 규정 원본'],
    ['approved · 승인됨', '관리자가 신뢰 가능하다고 승인한 자료', '검토 완료된 협력사 매뉴얼'],
    ['general · 일반', '특별한 승인 없이 수집한 보통 자료', '기본 권장값'],
    ['reference · 참고', '참고용이며 판단 근거로는 약한 자료', '커뮤니티 글, 오래된 문서'],
    ['blocked · 차단', '검색 결과에서 제외할 Source', '신뢰할 수 없거나 사용 중지할 자료'],
  ];
  const policyRows = [
    ['off · 확인 안 함', '출처 확인을 하지 않고 unverified로 표시', '시험용 외에는 비권장'],
    ['basic · 기본 확인', '원본 위치·내용 해시·접근 가능 여부와 게시자/날짜 메타데이터 확인', '대부분의 Source에 권장'],
    ['strict · 엄격 모드', '공개 웹은 HTTPS와 정상 TLS를 요구합니다. 허용 게시자가 있으면 게시자 이름도 정확히 일치해야 합니다.', '공식 웹사이트·규제 문서'],
    ['internal · 내부 자료', '로컬·메일·DB 같은 비공개 자료에서 신뢰 수준이 official 또는 approved이면 출처 검증 완료로 처리', '승인된 사내 문서'],
    ['corroborated · 여러 출처 대조', '같은 내용이 현재 Source 외에 2개 이상의 독립 Source에서도 발견돼야 출처 검증 완료', '여러 기관 자료 대조'],
  ];
  const deletionRows = [
    ['tombstone · 삭제 후보 표시', '원본에서 사라져도 바로 지우지 않고 삭제 후보로 표시', '가장 안전한 권장값'],
    ['keep · 계속 보존', '원본에서 사라져도 기존 색인을 유지', '기록 보존이 필요할 때'],
    ['remove-after-grace-days · 유예 후 제거', '설정한 일수 동안 계속 누락된 뒤 제거', '네트워크 장애 오인 방지'],
    ['remove · 제거', '정상 스캔에서 사라진 자료를 제거 대상으로 처리', '원본과 즉시 맞춰야 할 때 주의해서 사용'],
  ];
  const section = (title, intro, headers, rows, open=false) => h('details', { class: 'panel help-panel manual-section', open },
    h('summary', { text: title }), intro ? h('p', { class: 'muted', text: intro }) : null,
    table(headers, rows.map((row) => h('tr', {}, row.map((cell, index) => h('td', { text: cell, class: index === 0 ? 'term-name' : '' }))))));
  main.append(
    h('h2', { text: '도움말 / 사용자 매뉴얼' }),
    h('div', { class: 'notice' },
      h('strong', { text: '가장 쉬운 시작 방법' }),
      h('p', { text: '자료 연결 → + 새 자료 연결 → local_folder → 윈도우 탐색기에서 폴더 선택 → 저장 → 연결 테스트 → 미리보기 → 지금 색인' }),
      h('p', { text: '전용 폴더를 만들 필요는 없습니다. 기존 폴더나 드라이브를 직접 선택할 수 있습니다.' })),
    section('1. Source 입력항목', '필수 항목은 이름·유형·경로입니다. 나머지는 기본값으로 시작해도 됩니다.', ['항목', '뜻', '권장·예시'], termRows, true),
    section('2. 신뢰 수준', '자료의 중요도와 관리 상태를 사람이 분류하는 값입니다. 자동 사실 판정 점수가 아닙니다.', ['선택값', '뜻', '예시'], trustRows),
    section('3. 출처 검증 정책 · 엄격 모드', '출처 검증은 원본 위치·접근성·메타데이터·해시를 확인합니다. 문서 내용이 사실임을 보증하지 않습니다.', ['선택값', '실제 동작', '언제 사용'], policyRows, true),
    h('div', { class: 'panel' }, h('h3', { text: '게시자와 허용 게시자' }),
      h('p', { text: '게시자(publisher)는 문서를 발행한 기관·작성자 이름입니다. 모르면 비워도 됩니다.' }),
      h('p', { text: '허용 게시자는 엄격 모드에서 통과시킬 게시자 이름 목록입니다. 쉼표로 구분하며 문서에서 읽은 게시자 값과 대소문자를 제외하고 정확히 일치해야 합니다.' }),
      h('div', { class: 'help-code', text: '예: Example Corporation, 기술지원팀, 공공기관 자료실' }),
      h('p', { class: 'notice', text: '로컬 폴더 문서는 공개 웹처럼 게시자를 자동 확인하기 어렵습니다. 사내 승인 문서는 신뢰 수준 approved 또는 official + 내부 자료(internal) 정책을 사용하세요.' })),
    section('4. 삭제 정책', '네트워크 오류나 일시적인 권한 문제를 실제 삭제로 오인하지 않도록 처음에는 tombstone을 권장합니다.', ['선택값', '동작', '권장 상황'], deletionRows),
    h('div', { class: 'panel' }, h('h3', { text: '로컬 폴더와 드라이브 선택' }),
      h('p', { text: 'Source 편집 화면의 “윈도우 탐색기에서 폴더 선택”을 누르면 선택한 위치가 경로와 읽기 허용 목록에 함께 저장됩니다.' }),
      h('div', { class: 'help-code', text: 'D:\\\nD:\\Documents\nD:\\Company\\Manuals\n\\\\server\\share\\manuals' }),
      h('p', { text: 'D:만 직접 입력하면 D 드라이브의 현재 작업 폴더로 해석될 수 있어 모호합니다. 드라이브 전체는 탐색기에서 D:\\를 선택하세요.' }),
      h('p', { class: 'notice', text: '드라이브 전체는 휴지통, 캐시, 개발 환경, 프로그램 폴더와 개인 자료까지 포함할 수 있습니다. 반드시 미리보기와 제외 패턴을 확인하세요.' }),
      h('div', { class: 'help-code', text: '기본 제외 권장: $RECYCLE.BIN · System Volume Information · Windows · Program Files · Program Files (x86) · node_modules · .venv · .git' })),
    h('div', { class: 'panel' }, h('h3', { text: '메뉴 이름 한눈에 보기' }),
      table(['메뉴', '하는 일'], [
        ['자료 연결 (Sources)', '폴더·웹·메일·DB 등의 자료 위치 등록'], ['Collections', '검색 자료를 논리적 묶음으로 구분'],
        ['Jobs', '색인 작업의 진행·실패 확인'], ['Search Lab', '실제 검색 시험'], ['Schedules', '자동 색인 시간 설정'],
        ['Notifications', '실패·복구 알림 설정'], ['Credentials', '비밀번호·토큰을 화면에 다시 노출하지 않고 저장'], ['Settings', '서버 상태·계정·API 키·로그 관리'],
      ].map(([name, meaning]) => h('tr', {}, h('td', { class: 'term-name', text: name }), h('td', { text: meaning })))),
      h('p', { class: 'muted', text: '더 자세한 문서: docs/USER_GUIDE.ko.md' }))
  );
};

async function accountSettings(main) {
  const current = h('input', { type: 'password', autocomplete: 'current-password', id: 'change-current' });
  const next = h('input', { type: 'password', autocomplete: 'new-password', id: 'change-new' });
  const signOut = async (path, body) => {
    try { await request('POST', path, body); location.replace('/login'); } catch (err) { toast(err.message, 'err'); }
  };
  main.append(h('div', { class: 'panel' }, h('h3', { text: '관리자 계정' }),
    h('div', { class: 'grid2' }, field('현재 비밀번호', current), field('새 비밀번호', next)),
    h('div', { class: 'row' }, h('button', { id: 'change-password', text: '비밀번호 변경', onclick: () => {
      const body = { current: current.value, new_password: next.value };
      current.value = next.value = '';
      signOut('/auth/password', body);
    } }), h('button', { text: '모든 세션 로그아웃', onclick: () => signOut('/auth/logout-all') }))));
  if (!state.localRecovery) return;
  const [info, channels] = await Promise.all([request('GET', '/auth/recovery/settings'), api('GET', '/channels')]);
  const ch = select(channels.filter((c) => c.type === 'email').map((c) => [c.id, c.name]), info.smtp_channel);
  const address = h('input', { type: 'email', autocomplete: 'email' });
  const auth = h('input', { type: 'password', autocomplete: 'current-password' });
  const code = h('input', { maxLength: 8, inputMode: 'numeric', autocomplete: 'one-time-code' });
  const msg = h('p', { role: 'status' });
  const action = async (path, body) => {
    const result = await act(() => request('POST', '/auth/recovery/' + path, body));
    if (result) msg.textContent = result.verified ? '복구 이메일 확인 완료' :
      (result.sent ? '인증번호를 보냈습니다.' : 'SMTP 설정과 재발송 간격을 확인하세요.');
  };
  main.append(h('div', { class: 'panel' }, h('h3', { text: '로컬 복구 이메일' }),
    h('p', { text: [info.email_masked || '미등록', info.verified ? '확인됨' : '확인 필요',
      info.smtp_configured ? 'SMTP 구성됨' : 'SMTP 미구성'].join(' · ') }),
    h('div', { class: 'grid2' }, field('이메일', address), field('SMTP 채널', ch), field('현재 비밀번호', auth), field('8자리 인증번호', code)),
    h('div', { class: 'row' },
      h('button', { text: '저장 및 인증번호 보내기', onclick: () => {
        const body = { email: address.value, channel: ch.value, current: auth.value };
        address.value = auth.value = '';
        action('settings', body);
      } }),
      h('button', { text: '재발송', onclick: () => action('resend') }),
      h('button', { text: '이메일 확인', onclick: () => { const value = code.value; code.value = ''; action('verify', { code: value }); } })),
    msg));
}

async function serverSettings(main) {
  const server = await api('GET', '/server');
  const panel = h('div', { class: 'panel' }, h('h3', { text: '서버 관리' }), out(server),
    h('p', { text: '수동 시작은 raghub server start를 사용하세요. 부팅 시 Windows 서비스 설치에는 관리자 권한이 필요합니다.' }));
  if (server.local_controls) {
    const preview = h('div');
    const watchdog = h('input', { type: 'checkbox', checked: server.autostart?.watchdog });
    const controls = ['stop', 'restart'].map((action) => h('button', { text: action === 'stop' ? '서버 중지' : '서버 재시작', onclick: async () => {
      if (confirm('서버 연결이 잠시 종료됩니다. 계속할까요?')) {
        await act(() => api('POST', '/server/' + action, { confirm: true }), '서버에 요청을 보냈습니다.');
      }
    } }));
    const setTask = (enabled) => h('button', { text: enabled ? '확인 후 등록' : '등록 해제 확인', onclick: async () => {
      if (await act(() => api('POST', '/server/autostart', { confirm: true, enabled, watchdog: watchdog.checked }), '저장했습니다.')) go('settings');
    } });
    const toggle = h('button', { text: server.autostart?.enabled ? '로그인 자동 시작 해제' : '로그인 자동 시작 설정', onclick: async () => {
      clear(preview);
      const enabled = !server.autostart?.enabled;
      if (enabled) {
        const result = await act(() => api('GET', '/server-autostart-preview'));
        if (!result) return;
        preview.append(out(result.xml.join('\n')));
      }
      preview.append(setTask(enabled));
    } });
    panel.append(h('div', { class: 'row' }, controls, h('label', {}, watchdog, ' Watchdog'), toggle), preview);
  }
  main.append(panel);
}

VIEWS.settings = async (main) => {
  const [s, caps] = await Promise.all([api('GET', '/settings'), api('GET', '/capabilities')]);
  const kv = (obj) => table(['항목', '값'], Object.entries(obj).map(([k, v]) => h('tr', {}, h('td', { text: k }), h('td', { class: 'mono', text: typeof v === 'object' ? JSON.stringify(v) : String(v) }))));
  const capRows = (obj) => Object.entries(obj).map(([k, v]) => h('tr', {}, h('td', { text: k }), h('td', {}, badge(v.available ? '사용 가능' : '미활성', v.available ? 'ok' : 'warn')),
    h('td', { class: 'mono', text: (v.requires || []).join(', ') }), h('td', { text: v.note || '' })));
  const keyBox = h('div', {});
  main.append(h('h2', { text: 'Settings / Capabilities' }),
    h('div', { class: 'panel' }, h('h3', { text: '서버 설정 (읽기 전용)' }), kv(s)),
    h('div', { class: 'panel' }, h('h3', { text: '커넥터' }), table(['유형', '상태', '필요 패키지', '비고'], capRows(caps.connectors))),
    h('div', { class: 'panel' }, h('h3', { text: '파일 형식' }), table(['형식', '상태', '필요 패키지', '비고'], capRows(caps.parsers))),
    h('div', { class: 'panel' }, h('h3', { text: '백엔드' }), kv({ embedding: caps.embedding, vector: caps.vector, credentials: caps.credentials, search_modes: caps.search_modes, mcp: caps.mcp })));
  if (state.scope !== 'admin') return;
  await accountSettings(main);
  await serverSettings(main);
  const mcpUrl = location.origin + '/mcp';
  const localMcpUrl = 'http://127.0.0.1:' + s.port + '/mcp';
  const copyMcpAddress = async (value) => {
    try {
      await navigator.clipboard.writeText(value);
      toast('MCP 서버 주소를 복사했습니다.', 'ok');
    } catch (err) {
      const fallback = h('textarea', { value });
      fallback.style.position = 'fixed'; fallback.style.left = '-9999px';
      document.body.appendChild(fallback); fallback.select();
      const copied = document.execCommand('copy'); fallback.remove();
      toast(copied ? 'MCP 서버 주소를 복사했습니다.' : '복사하지 못했습니다. 주소를 직접 선택해 주세요.', copied ? 'ok' : 'err');
    }
  };
  const clientExample = JSON.stringify({
    mcpServers: {
      'local-rag-hub': {
        type: 'streamable-http',
        url: mcpUrl,
        headers: { Authorization: 'Bearer <발급한 API 키>' },
      },
    },
  }, null, 2);
  main.append(h('div', { class: 'panel mcp-connect-panel' },
    h('h3', { text: 'MCP 서버 연결' }),
    h('p', {}, '상태: ', badge(caps.mcp.available ? '사용 가능' : '미활성', caps.mcp.available ? 'ok' : 'warn'),
      ' · 전송 방식: ', h('strong', { text: 'Streamable HTTP' })),
    h('div', { class: 'field wide' }, h('label', { text: 'MCP 서버 주소 · 현재 접속 기준' }),
      h('div', { class: 'row' }, h('code', { class: 'help-code mono', text: mcpUrl }),
        h('button', { text: '주소 복사', onclick: () => copyMcpAddress(mcpUrl) }))),
    mcpUrl === localMcpUrl ? null : h('div', { class: 'field wide' }, h('label', { text: '이 PC에서만 사용할 로컬 주소' }),
      h('div', { class: 'row' }, h('code', { class: 'help-code mono', text: localMcpUrl }),
        h('button', { text: '주소 복사', onclick: () => copyMcpAddress(localMcpUrl) }))),
    h('p', { text: '인증 헤더: Authorization: Bearer <발급한 API 키>' }),
    h('p', { class: 'muted', text: 'read 키: 검색·Source 목록·작업 상태 조회용 · admin 키: 색인 실행·작업 취소·출처 검증까지 허용' }),
    h('details', { class: 'manual-section' }, h('summary', { text: 'MCP 클라이언트 설정 예시' }),
      h('pre', { class: 'out', text: clientExample }),
      h('p', { class: 'muted', text: '<발급한 API 키> 부분만 실제 키로 바꾸세요. API 키는 지금 한 번만 표시되며 채팅이나 문서에 남기지 마세요.' }))));
  const keys = await api('GET', '/keys');
  const kname = h('input', { placeholder: '키 이름' });
  const kscope = select(['read', 'admin'], 'read');
  main.append(h('div', { class: 'panel' }, h('h3', { text: 'API 키' }), keyBox,
    table(['ID', '이름', '범위', '생성', ''], keys.map((k) => h('tr', {}, h('td', { class: 'mono', text: k.id }), h('td', { text: k.name }), h('td', {}, badge(k.scope, k.scope === 'admin' ? 'warn' : 'mute')), h('td', { text: fmtTime(k.created_at) }),
      h('td', {}, h('button', { class: 'danger', text: '폐기', onclick: async () => { await act(() => api('DELETE', '/keys/' + k.id), '폐기했습니다.'); go('settings'); } }))))),
    h('div', { class: 'row' }, kname, kscope, h('button', { class: 'primary', text: '키 발급', onclick: async () => {
      const r = await act(() => api('POST', '/keys', { name: kname.value.trim() || 'key', scope: kscope.value }));
      if (r) { clear(keyBox).append(h('div', { class: 'newkey' }, h('strong', { text: '지금만 표시됩니다. 안전한 곳에 보관하세요: ' }), h('span', { class: 'mono', text: r.key }))); toast('키를 발급했습니다.', 'ok'); }
    } }))),
    h('div', { class: 'panel' }, h('h3', { text: '로그' }), h('div', { class: 'row' },
      h('button', { text: 'JSON 내보내기', onclick: () => download('json') }), h('button', { text: 'TXT 내보내기', onclick: () => download('txt') }),
      h('button', { text: '보존 정책 적용', onclick: async () => { const r = await act(() => api('POST', '/logs/retention'), '적용했습니다.'); if (r) toast(pretty(r), 'ok'); } }),
      h('button', { text: '최근 로그 보기', onclick: async () => { const r = await act(() => api('GET', '/logs?limit=100')); if (r) clear(logOut).append(out(r.map((x) => new Date(x.ts * 1000).toLocaleString('ko-KR') + ' [' + x.level + '] ' + x.component + ': ' + x.message).join('\n') || '(비어 있음)')); } })),
      logOut));
};
const logOut = h('div', {});
async function download(fmt) {
  const resp = await fetch('/api/v1/logs/export?fmt=' + fmt);
  if (!resp.ok) { toast('내보내기 실패: HTTP ' + resp.status, 'err'); return; }
  const blob = new Blob([fmt === 'json' ? JSON.stringify(await resp.json(), null, 2) : await resp.text()], { type: 'text/plain;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = h('a', { href: url, download: 'lrh-logs.' + fmt });
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// ------------------------------------------------------------------ boot
document.addEventListener('DOMContentLoaded', async () => {
  for (const b of document.querySelectorAll('#nav button')) b.addEventListener('click', () => go(b.dataset.tab));
  $('#logout').addEventListener('click', async () => {
    try { await request('POST', '/auth/logout'); location.replace('/login'); }
    catch (err) { toast(err.message, 'err'); }
  });
  $('#login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const password = $('#login-password').value;
    $('#login-password').value = '';
    try {
      state.csrf = (await request('GET', '/auth/form')).csrf;
      const result = await request('POST', '/auth/login', { username: $('#login-name').value, password });
      if (result.bootstrap_required) { state.csrf = result.csrf; showBootstrap(); return; }
      location.replace('/admin');
    } catch (err) { showLogin('로그인에 실패했습니다. 잠시 후 다시 시도하세요.'); }
  });
  $('#bootstrap-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const next = $('#bootstrap-password').value;
    const confirmPassword = $('#bootstrap-confirm').value;
    $('#bootstrap-password').value = '';
    $('#bootstrap-confirm').value = '';
    if (next !== confirmPassword) {
      $('#bootstrap-error').textContent = '새 비밀번호가 서로 일치하지 않습니다.';
      return;
    }
    try {
      await request('POST', '/auth/bootstrap', { username: 'admin', password: 'admin', new_password: next });
      location.replace('/admin');
    } catch (err) { $('#bootstrap-error').textContent = err.message; }
  });
  if (location.pathname === '/admin') {
    try { await enter(); } catch (err) { location.replace('/login'); }
    return;
  }
  if (location.pathname === '/recover') {
    $('#recovery').classList.remove('hidden');
    $('#request-code').addEventListener('click', async () => {
      try {
        state.csrf = (await request('GET', '/auth/form')).csrf;
        await request('POST', '/auth/recovery/request', { username: $('#recovery-name').value });
        $('#reset-message').textContent = '복구 이메일이 확인되면 인증번호를 보냅니다.';
      } catch (err) { $('#reset-message').textContent = err.message; }
    });
    $('#recovery-form').addEventListener('submit', async (e) => {
      e.preventDefault();
      const body = { username: $('#recovery-name').value, code: $('#reset-code').value, new_password: $('#reset-password').value };
      $('#reset-password').value = '';
      try {
        state.csrf = (await request('GET', '/auth/form')).csrf;
        await request('POST', '/auth/recovery/reset', body);
        location.replace('/login');
      } catch (err) { $('#reset-message').textContent = err.message; }
    });
  } else {
    showLogin('');
    try {
      const form = await request('GET', '/auth/form');
      state.csrf = form.csrf;
      $('#recover-link').classList.toggle('hidden', !form.local_recovery);
      $('#bootstrap-hint').classList.toggle('hidden', !form.bootstrap_available);
    } catch (err) { $('#login-error').textContent = err.message; }
  }
});
