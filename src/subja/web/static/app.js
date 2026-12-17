import { SubtitlePreviewEngine, formatTimestamp } from './preview.js';

const byId = id => document.getElementById(id);
const runForm = byId('run-form');
const previewForm = byId('preview-options');
const burnForm = byId('burn-form');
const renderFields = ['srt_format', 'style', 'margin_v', 'font', 'max_cue_chars', 'resolution'];
const stages = {
  l1_asr: 'L1 识别',
  l2_segment: 'L2 切轴',
  l3_translate: 'L3 翻译',
  l4_render: 'L4 导出',
  burn: '硬字幕压制',
};
const layerMeta = {
  l1_asr: ['L1', '识别'],
  l2_segment: ['L2', '切轴'],
  l3_translate: ['L3', '翻译'],
  l4_render: ['L4', '导出'],
};
const QC_CODE_LABELS = {
  SEGMENT_MAPPING: '字幕条数或编号映射不一致',
  BLANK_LINE_IN_CUE: '译文包含空行',
  DUPLICATE_ID: '字幕编号重复',
  TIMESTAMP: '时间戳异常',
  BEYOND_DURATION: '超出视频总时长',
  OVERLAP_OR_ORDER: '时间轴重叠或乱序',
  EMPTY_TEXT: '译文为空',
  DUPLICATE_TEXT: '与上一条译文重复',
  ENCODING_OR_CONTROL: '包含异常编码或控制字符',
  SOURCE_CONTINUATION: '句末未完/承接下文',
  POSSIBLE_TRUNCATION: '译文可能被截断',
  TRANSLATION_TIMING: '译文与原文时间轴不一致',
  NUMBER_MISMATCH: '数字可能不一致',
  TRANSLATION_OMISSION: '译文偏短/可能漏译',
  ASR_LONG_GAP_OR_STRETCH: '语音停顿过长或拉长',
  JAPANESE_SOURCE_REMAINS: '残留日语假名未译',
  TRANSLATION_WRAPPER: '包含多余原文/译文前缀',
};
const MODEL_REQUIRED_MSG = '请先选择或填写翻译模型（可点击“刷新模型”读取本机已安装的 Ollama 模型）';
const videoPath = /\.(?:mp4|mkv|mov|webm|m4v|avi)$/i;
const SVG_NS = byId('brand-icon').namespaceURI;
const THEME_KEY = 'subja_theme';
const SIDEBAR_KEY = 'subja_sidebar_collapsed';
const SHOW_WORK_DIRS_KEY = 'subja_show_work_dirs';

const ICONS = {
  directory: [
    ['path', { d: 'M3 6.5A2.5 2.5 0 0 1 5.5 4h4l2 2.5h7A2.5 2.5 0 0 1 21 9v8.5a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5z' }],
  ],
  video: [
    ['rect', { x: '3', y: '5', width: '18', height: '14', rx: '3' }],
    ['path', { d: 'M10 9.5l5 2.5-5 2.5z' }],
  ],
  subtitle: [
    ['rect', { x: '3', y: '5', width: '18', height: '14', rx: '2.5' }],
    ['path', { d: 'M7 11h10M7 15h6' }],
  ],
  work_dir: [
    ['path', { d: 'M12 3l8 4.5v9L12 21l-8-4.5v-9z' }],
    ['path', { d: 'M12 12l8-4.5M12 12v9M12 12L4 7.5' }],
  ],
  json: [
    ['path', { d: 'M8 4c-1.5 0-2 .8-2 2v3.5C6 10.8 5 12 4 12c1 0 2 1.2 2 2.5V18c0 1.2.5 2 2 2' }],
    ['path', { d: 'M16 4c1.5 0 2 .8 2 2v3.5c0 1.3 1 2.5 2 2.5-1 0-2 1.2-2 2.5V18c0 1.2-.5 2-2 2' }],
  ],
  preview: [
    ['path', { d: 'M5 4.5l14 7.5-14 7.5z' }],
  ],
  toJob: [
    ['path', { d: 'M12 5v14M5 12h14' }],
  ],
  browse: [
    ['path', { d: 'M7 17L17 7M9 7h8v8' }],
  ],
  copy: [
    ['rect', { x: '9', y: '9', width: '11', height: '11', rx: '2' }],
    ['path', { d: 'M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1' }],
  ],
  sun: [
    ['circle', { cx: '12', cy: '12', r: '4' }],
    ['path', { d: 'M12 2.5v2M12 19.5v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2.5 12h2M19.5 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4' }],
  ],
  moon: [
    ['path', { d: 'M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z' }],
  ],
  collapse: [
    ['rect', { x: '3', y: '4', width: '18', height: '16', rx: '3' }],
    ['path', { d: 'M9 4v16M15.5 9.5L13 12l2.5 2.5' }],
  ],
  expand: [
    ['rect', { x: '3', y: '4', width: '18', height: '16', rx: '3' }],
    ['path', { d: 'M9 4v16M13.5 9.5L16 12l-2.5 2.5' }],
  ],
  expandWindow: [
    ['path', { d: 'M8 3H5a2 2 0 0 0-2 2v3M21 8V5a2 2 0 0 0-2-2h-3M3 16v3a2 2 0 0 0 2 2h3M16 21h3a2 2 0 0 0 2-2v-3' }],
  ],
  collapseWindow: [
    ['path', { d: 'M4 14h6v6M20 10h-6V4M14 10l7-7M10 14l-7 7' }],
  ],
};

function svgIcon(name, className) {
  const svg = document.createElementNS(SVG_NS, 'svg');
  svg.setAttribute('viewBox', '0 0 24 24');
  svg.setAttribute('fill', 'none');
  svg.setAttribute('stroke', 'currentColor');
  svg.setAttribute('stroke-width', '1.8');
  svg.setAttribute('stroke-linecap', 'round');
  svg.setAttribute('stroke-linejoin', 'round');
  svg.setAttribute('aria-hidden', 'true');
  if (className) svg.setAttribute('class', className);
  for (const [tag, attrs] of ICONS[name] ?? []) {
    const shape = document.createElementNS(SVG_NS, tag);
    for (const [key, val] of Object.entries(attrs)) shape.setAttribute(key, val);
    svg.append(shape);
  }
  return svg;
}

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function button(text, handler, className) {
  const element = node('button', text, className);
  element.type = 'button';
  element.addEventListener('click', handler);
  return element;
}

function iconButton(iconName, label, handler, className) {
  const btn = button(undefined, handler, className);
  btn.append(svgIcon(iconName));
  btn.setAttribute('aria-label', label);
  btn.title = label;
  return btn;
}

function readPref(key, fallback = '') {
  try {
    return localStorage.getItem(key) ?? fallback;
  } catch {
    return fallback;
  }
}

function writePref(key, value) {
  try {
    localStorage.setItem(key, value);
  } catch {
    // Ignore storage quota or private mode restrictions.
  }
}

function applyTheme(theme) {
  const light = theme === 'light';
  if (light) document.documentElement.dataset.theme = 'light';
  else delete document.documentElement.dataset.theme;
  byId('color-scheme-meta').content = light ? 'light' : 'dark';
  const toggle = byId('toggle-theme');
  toggle.replaceChildren(svgIcon(light ? 'moon' : 'sun'));
  const label = light ? '切换深色主题' : '切换浅色主题';
  toggle.setAttribute('aria-label', label);
  toggle.title = label;
}

function applySidebarState(collapsed) {
  byId('workbench').classList.toggle('is-sidebar-collapsed', collapsed);
  const toggle = byId('toggle-sidebar');
  toggle.replaceChildren(svgIcon(collapsed ? 'expand' : 'collapse'));
  toggle.setAttribute('aria-expanded', String(!collapsed));
  const label = collapsed ? '展开媒体文件栏' : '收起媒体文件栏';
  toggle.setAttribute('aria-label', label);
  toggle.title = label;
}

async function copyText(text, successMessage = '已复制到剪贴板') {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const area = node('textarea');
      area.value = text;
      area.style.position = 'fixed';
      area.style.opacity = '0';
      document.body.append(area);
      area.select();
      document.execCommand('copy');
      area.remove();
    }
    notify(successMessage);
  } catch {
    notify('复制失败，请手动复制。', 'bad');
  }
}

async function api(path, { method = 'GET', query, body, signal } = {}) {
  const search = new URLSearchParams(query);
  const response = await fetch(search.size ? path + '?' + search : path, {
    method, signal,
    ...(body === undefined ? {} : {
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const detail = data?.detail;
    const message = Array.isArray(detail) ?
      detail.map(error => error.loc.slice(1).join('.') + ' · ' + error.msg).join('\n') : detail;
    const error = new Error(message || '请求失败（' + response.status + '）');
    error.status = response.status;
    throw error;
  }
  return data;
}

let toastTimer;
function notify(message, tone = '') {
  const toast = byId('toast');
  toast.textContent = message;
  toast.dataset.tone = tone;
  toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, tone === 'bad' ? 7500 : 3600);
}

function action(handler) {
  return async event => {
    event?.preventDefault();
    try {
      await handler(event);
    } catch (error) {
      notify(error.message, 'bad');
    }
  };
}

function values(form, fields) {
  const result = {};
  for (const key of fields) {
    const field = form.elements.namedItem(key);
    if (field.type === 'checkbox') {
      result[key] = field.checked;
      continue;
    }
    const raw = field.value;
    if (!field.validity.valid) {
      throw new Error(field.labels[0].textContent.trim() + '：' + field.validationMessage);
    }
    if (!raw.trim()) continue;
    if (field.type === 'number') {
      if (!/^[0-9]+$/.test(raw) || !Number.isSafeInteger(Number(raw))) {
        throw new Error(field.labels[0].textContent.trim() + '必须为整数。');
      }
      result[key] = Number(raw);
    } else {
      result[key] = raw;
    }
  }
  return result;
}

let currentView = 'workspace';
function showView(view) {
  if (currentView === view) return;
  currentView = view;
  byId('workspace-view').hidden = view !== 'workspace';
  byId('jobs-view').hidden = view !== 'jobs';
  byId('show-workspace').setAttribute('aria-pressed', String(view === 'workspace'));
  byId('show-jobs').setAttribute('aria-pressed', String(view === 'jobs'));
  if (view === 'jobs') {
    setFullwindow(false);
    byId('video').pause();
    syncStreams();
    refreshJobs();
  } else {
    engine.resize();
  }
}

let directory = '';
let fileRequest = 0;
let currentEntries = [];
const diskStageByPath = new Map();
let showWorkDirs = readPref(SHOW_WORK_DIRS_KEY) === '1';

function normalizeTargetPath(path) {
  return String(path || '')
    .trim()
    .replace(/\\/g, '/')
    .split('/')
    .filter(part => part && part !== '.')
    .join('/');
}

function renderFileList() {
  const entries = showWorkDirs ? currentEntries : currentEntries.filter(entry => entry.kind !== 'work_dir');
  byId('files-list').replaceChildren(...entries.map(fileRow));
  highlightSelectedFile();
  const status = byId('files-status');
  status.hidden = entries.length > 0;
  status.textContent = currentEntries.length ?
    '此目录中的 .work 缓存目录已隐藏，勾选「显示缓存目录」可查看。' : '此目录中没有可用素材。';
}

async function browse(path = directory) {
  const request = ++fileRequest;
  const status = byId('files-status');
  status.hidden = false;
  status.textContent = '正在读取目录…';
  try {
    const data = await api('/api/files', { query: { path } });
    if (request !== fileRequest) return;
    directory = data.path === '.' ? '' : data.path;
    const crumbs = byId('breadcrumbs');
    crumbs.replaceChildren(button(byId('root-name').dataset.online === 'true' ? byId('root-name').textContent : '根目录',
      () => browse('')));
    let crumbPath = '';
    for (const part of directory.split('/').filter(Boolean)) {
      crumbPath = crumbPath ? crumbPath + '/' + part : part;
      const destination = crumbPath;
      crumbs.append(node('span', '/'), button(part, () => browse(destination)));
    }
    crumbs.lastElementChild.setAttribute('aria-current', 'page');
    currentEntries = data.entries;
    for (const entry of currentEntries) {
      if (entry.kind === 'video' || entry.kind === 'srt') {
        diskStageByPath.set(normalizeTargetPath(entry.path), entry.disk_stage ?? 'none');
      }
    }
    renderFileList();
    updateCleanControls();
  } catch (error) {
    if (request === fileRequest) status.textContent = error.message;
  }
}

function fillRunField(fieldName, path) {
  showView('jobs');
  const input = runForm.elements.namedItem(fieldName);
  input.value = path;
  if (fieldName === 'input_path') runForm.elements.namedItem('from_srt').value = '';
  else if (fieldName === 'from_srt') runForm.elements.namedItem('input_path').value = '';
  updateRunFormState();
  input.focus();
}

function fileRow(entry) {
  const kinds = {
    directory: ['directory', '目录'],
    work_dir: ['work_dir', '工作区'],
    video: ['video', entry.has_work_dir ? '视频 · 已有缓存' : '视频'],
    srt: ['subtitle', 'SRT 字幕'],
    json: ['json', '术语表'],
    ass: ['subtitle', 'ASS 字幕'],
  };
  const [iconName, description] = kinds[entry.kind];
  const fillField = { video: 'input_path', srt: 'from_srt', json: 'glossary_path' }[entry.kind];
  const isMedia = entry.kind === 'video' || entry.kind === 'srt';
  const mediaState = isMedia ? deriveMediaState(entry.path, entry.disk_stage) : null;
  const row = node('li', undefined, 'file-row');
  row.dataset.kind = entry.kind;
  row.dataset.path = entry.path;
  if (entry.work_dir) row.dataset.workDir = entry.work_dir;

  let mainClick;
  if (entry.kind === 'directory') mainClick = action(() => browse(entry.path));
  else if (entry.kind === 'json') mainClick = () => fillRunField('glossary_path', entry.path);
  else if (entry.kind === 'ass') mainClick = null;
  else mainClick = action(() => openWorkspace(entry.path));

  const entryNode = mainClick ? button(undefined, mainClick, 'file-entry') : node('span', undefined, 'file-entry');
  entryNode.append(svgIcon(iconName, 'file-svg'));
  const textBox = node('span', undefined, 'file-text');
  const nameLine = node('span', undefined, 'file-name-line');
  const nameEl = node('span', entry.name, 'file-name');
  nameEl.title = entry.name;
  nameLine.append(nameEl);
  if (entry.kind === 'video' && entry.has_work_dir) {
    const dot = node('span', undefined, 'cache-dot');
    dot.title = '已有 .work 缓存';
    dot.setAttribute('aria-label', '已有缓存');
    nameLine.append(dot);
  }
  if (mediaState && mediaState.code !== 'none') {
    const stateBadge = node('span', mediaState.label, 'file-state-badge');
    stateBadge.dataset.tone = mediaState.tone;
    stateBadge.title = '当前状态：' + mediaState.label;
    nameLine.append(stateBadge);
  }
  textBox.append(nameLine, node('small', description, 'file-meta'));
  entryNode.append(textBox);
  row.append(entryNode);

  const actionsWrap = node('div', undefined, 'file-actions');
  if (entry.kind === 'video' || entry.kind === 'srt' || entry.kind === 'work_dir') {
    const previewBtn = button('预览', action(() => openWorkspace(entry.path)), 'file-text-btn');
    previewBtn.title = '打开预览：' + entry.name;
    actionsWrap.append(previewBtn);
  }
  if (entry.kind === 'work_dir') {
    const browseBtn = button('浏览目录', action(() => browse(entry.path)), 'file-text-btn');
    browseBtn.title = '浏览工作区目录：' + entry.name;
    actionsWrap.append(browseBtn);
  }
  if (fillField) {
    const locked = Boolean(isMedia && mediaState?.active);
    const label = entry.kind === 'json' ? '设为术语表' : (locked ? '处理中' : '加入任务');
    const jobBtn = button(label, () => fillRunField(fillField, entry.path), 'file-text-btn');
    jobBtn.disabled = locked;
    jobBtn.title = locked ?
      mediaState.label + '，请等待当前任务完成或取消' :
      label + '：' + entry.name;
    actionsWrap.append(jobBtn);
  }
  if (actionsWrap.childElementCount === 1) actionsWrap.classList.add('is-single');
  row.classList.toggle('has-actions', actionsWrap.childElementCount > 0);
  if (actionsWrap.childElementCount) row.append(actionsWrap);
  return row;
}

function highlightSelectedFile() {
  const activeTarget = workspace?.target_path;
  const activeWork = workspace?.work_dir;
  for (const row of byId('files-list').children) {
    const path = row.dataset.path;
    const work = row.dataset.workDir;
    const selected = Boolean(workspace && (
      path === activeTarget || path === activeWork || (work && work === activeWork)
    ));
    row.classList.toggle('is-selected', selected);
  }
}

let workspace = null;
let workspaceBusy = false;
let previewData = null;
let previewTimer;
let previewRequest;
let extraOutputs = [];
let issuesById = new Map();
const dirtyEdits = new Map();
const editorRows = new Map();
let activeIndices = [];
let onlyQc = false;
let fullwindow = false;
const engine = new SubtitlePreviewEngine(byId('stage'), byId('video'), byId('subtitle-overlay'), markCurrent);

function setFullwindow(active) {
  const next = Boolean(active);
  if (fullwindow === next) return;
  fullwindow = next;
  byId('stage-frame').classList.toggle('is-fullwindow', fullwindow);
  document.body.classList.toggle('is-fullwindow-open', fullwindow);
  const toggle = byId('toggle-fullwindow');
  toggle.replaceChildren(
    svgIcon(fullwindow ? 'collapseWindow' : 'expandWindow'),
    node('span', fullwindow ? '退出全窗口' : '全窗口'),
  );
  toggle.setAttribute('aria-pressed', String(fullwindow));
  const label = fullwindow ? '退出全窗口（Esc）' : '全窗口预览';
  toggle.setAttribute('aria-label', label);
  toggle.title = label;
  requestAnimationFrame(() => engine.resize());
}

function setWorkspaceLoaded(loaded) {
  if (!loaded) setFullwindow(false);
  byId('workspace-empty').hidden = loaded;
  byId('workspace-body').hidden = !loaded;
}

function syncPreviewPills() {
  const styleVal = previewForm.elements.namedItem('style').value;
  const formatVal = previewForm.elements.namedItem('srt_format').value;
  for (const btn of previewForm.querySelectorAll('[data-style-value]')) {
    btn.setAttribute('aria-pressed', String(btn.dataset.styleValue === styleVal));
  }
  for (const btn of previewForm.querySelectorAll('[data-format-value]')) {
    btn.setAttribute('aria-pressed', String(btn.dataset.formatValue === formatVal));
  }
}

function markCurrent(indices, now, duration) {
  byId('current-time').value = formatTimestamp(now);
  const progress = byId('playback-progress');
  progress.max = duration || 1;
  progress.value = now;
  if (indices.length === activeIndices.length && indices.every((index, i) => index === activeIndices[i])) return;
  for (const index of activeIndices) editorRows.get(index)?.classList.remove('is-active');
  activeIndices = indices;
  for (const index of indices) editorRows.get(index)?.classList.add('is-active');
  showCurrentCue();
}

function showCurrentCue() {
  byId('current-cue').value = activeIndices.length ?
    '第 ' + activeIndices.map(index => index + 1).join('、') + ' 条' :
    workspace ? (workspace.media_url ? '当前无字幕' : '点击时间戳预览字幕') : '尚未选择工作区';
}

function burnVideo() {
  if (!workspace?.media_url) return null;
  const target = workspace.target_path;
  if (videoPath.test(target)) return target;
  const source = workspace.manifest?.input?.path || target.replace(/\.work$/, '');
  return videoPath.test(source) ? source : null;
}

function updateControls() {
  const ready = Boolean(workspace?.layers.l3_translate.complete);
  const busy = workspaceBusy;
  const dirty = dirtyEdits.size > 0;
  byId('preview-fields').disabled = busy || !ready;
  byId('refresh-workspace').disabled = busy || !workspace;
  byId('export-subtitles').disabled = busy || !ready || dirty;
  updateCleanControls();
  const burnTarget = burnVideo();
  const burnState = burnTarget ? deriveMediaState(burnTarget) : null;
  const burnLocked = Boolean(burnState?.active);
  const canBurn = Boolean(burnTarget) && !burnLocked;
  byId('open-burn').disabled = busy || !canBurn;
  byId('burn-fields').disabled = byId('burn-submit').disabled = busy || !canBurn;
  byId('burn-hint').textContent = burnLocked ?
    '该视频正在处理中，请等待当前任务完成或取消后再压制。' :
    burnTarget ? '将使用当前工作区已生成的 ASS 字幕进行压制。' :
      '此工作区没有关联视频文件，无法压制硬字幕。';
  byId('save-edits').disabled = byId('discard-edits').disabled = busy || !dirty;
  byId('dirty-count').textContent = dirtyEdits.size;
  byId('save-bar').hidden = !dirty;
}

function setWorkspaceBusy(busy) {
  workspaceBusy = busy;
  for (const editor of byId('subtitle-list').querySelectorAll('textarea')) editor.disabled = busy;
  updateControls();
}

async function workspaceAction(handler) {
  if (workspaceBusy) return;
  setWorkspaceBusy(true);
  try {
    await handler();
  } finally {
    setWorkspaceBusy(false);
  }
}

function outputTagLabel(path) {
  if (path.endsWith('.zh.srt')) return '中文字幕';
  if (path.endsWith('.bilingual.srt')) return '双语字幕';
  if (path.endsWith('.ass')) return 'ASS 字幕';
  if (path.endsWith('.subja.mp4')) return '硬字幕视频';
  return '导出文件';
}

function displayWorkspace(data) {
  workspace = data;
  setWorkspaceLoaded(true);
  const baseName = data.target_path.split('/').filter(Boolean).pop() || data.target_path;
  byId('preview-heading').textContent = baseName;

  byId('layers').replaceChildren(...Object.keys(stages).slice(0, 4).map(key => {
    const layer = data.layers[key];
    const [shortCode, shortLabel] = layerMeta[key];
    const pill = node('li', undefined, 'layer-pill');
    const stateLabel = layer.complete ? '已就绪' : layer.exists ? '未完成' : '未生成';
    if (layer.complete) pill.dataset.tone = 'good';
    else if (layer.exists) pill.dataset.tone = 'warn';
    const codeRow = node('span', undefined, 'layer-pill-code');
    const dot = node('span', undefined, 'layer-dot');
    dot.setAttribute('aria-hidden', 'true');
    codeRow.append(dot, node('span', shortCode));
    pill.append(codeRow, node('span', shortLabel, 'layer-pill-label'));
    pill.title = stages[key] + '：' + stateLabel;
    return pill;
  }));

  const outputs = [...new Set([...data.outputs, ...extraOutputs])];
  const outputsList = byId('outputs');
  if (!outputs.length) {
    outputsList.replaceChildren(node('li', '暂无导出文件', 'muted'));
  } else {
    outputsList.replaceChildren(...outputs.map(path => {
      const chip = node('li', undefined, 'output-chip');
      const pathNode = node('span', path, 'output-path mono');
      pathNode.title = path;
      chip.append(
        node('span', outputTagLabel(path), 'output-tag'),
        pathNode,
        iconButton('copy', '复制路径：' + path, () => copyText(path, '已复制导出文件路径'), 'file-action-btn'),
      );
      return chip;
    }));
  }

  engine.setMedia(data.media_url);
  engine.resize();
  showCurrentCue();
  highlightSelectedFile();
  syncPreviewPills();
}

async function openWorkspace(path) {
  if (workspaceBusy || (dirtyEdits.size && !window.confirm('放弃当前未保存的修改并打开工作区？'))) return;
  await workspaceAction(async () => {
    const data = await api('/api/workspace', { query: { path } });
    stopPreview();
    if (workspace?.target_path !== data.target_path) {
      engine.setMedia(null);
      extraOutputs = [];
      byId('cue-search').value = '';
    }
    dirtyEdits.clear();
    showView('workspace');
    displayWorkspace(data);
    applyPreview(null);
    await refreshPreview();
  });
}

function stopPreview() {
  clearTimeout(previewTimer);
  previewRequest?.abort();
  previewRequest = null;
}

function applyPreview(data) {
  const unitsChanged = JSON.stringify(previewData?.units) !== JSON.stringify(data?.units);
  previewData = data;
  engine.setPreview(data);
  const size = data?.resolution;
  byId('preview-resolution').value = size ? size.width + ' × ' + size.height : '—';
  byId('preview-font').value = data?.font ?
    data.font.name + ' · ' + data.font.scale.toFixed(2) + '×' : '—';
  const stats = data?.stats;
  byId('cue-count').textContent = stats?.cue_count ?? '—';
  byId('two-line-ratio').textContent = stats ? (stats.two_line_ratio * 100).toFixed(1) + '%' : '—';
  for (const [id, count, limit] of [
    ['max-line-chars', stats?.max_line_chars, 20], ['three-line-count', stats?.three_line_count, 0],
  ]) {
    const metric = byId(id);
    metric.textContent = count ?? '—';
    metric.dataset.tone = count == null ? '' : count <= limit ? 'good' : 'bad';
  }
  const qcChanged = displayQc(data?.qc ?? workspace?.qc);
  if (unitsChanged || qcChanged) renderEditor();
}

async function refreshPreview() {
  stopPreview();
  const status = byId('preview-status');
  if (!workspace?.layers.l3_translate.complete) {
    status.textContent = workspace ? '等待 L3 翻译完成' : '';
    return;
  }
  const request = new AbortController();
  previewRequest = request;
  status.textContent = '正在排版…';
  try {
    const body = { target_path: workspace.target_path, ...values(previewForm, renderFields) };
    const data = await api('/api/workspace/preview', { method: 'POST', body, signal: request.signal });
    if (previewRequest !== request) return;
    applyPreview(data);
    status.textContent = '预览已更新';
  } catch (error) {
    if (previewRequest === request) status.textContent = error.message;
  } finally {
    if (previewRequest === request) previewRequest = null;
  }
}

let qcSignature = '';
function displayQc(qc) {
  const issues = qc?.issues ?? [];
  const signature = JSON.stringify(issues);
  if (qcSignature === signature) return false;
  qcSignature = signature;
  issuesById = new Map();
  const global = byId('global-qc');
  global.replaceChildren();
  for (const issue of issues) {
    if (issue.id == null) {
      global.append(issueBadge(issue));
    } else {
      if (!issuesById.has(issue.id)) issuesById.set(issue.id, []);
      issuesById.get(issue.id).push(issue);
    }
  }
  global.hidden = !global.childElementCount;
  byId('qc-count').textContent = issues.length;
  return true;
}

function issueBadge(issue) {
  const label = QC_CODE_LABELS[issue.code] ?? issue.code;
  const badge = node('li', issue.range ? label + '（' + issue.range + '）' : label);
  badge.title = issue.range ? issue.code + ' · ' + issue.range : issue.code;
  return badge;
}

function autoResize(el) {
  el.style.height = 'auto';
  el.style.height = Math.max(el.scrollHeight, 26) + 'px';
}

function resizeAllCues() {
  for (const textarea of byId('subtitle-list').querySelectorAll('textarea')) {
    autoResize(textarea);
  }
}

function renderEditor() {
  const search = byId('cue-search').value.trim().toLowerCase();
  const all = previewData?.units ?? [];
  const visible = all.filter(unit => {
    const text = dirtyEdits.get(unit.index) ?? unit.text;
    return (!onlyQc || issuesById.has(unit.id)) &&
      (!search || [unit.source_text, text].some(value => value.toLowerCase().includes(search)));
  });
  editorRows.clear();
  byId('subtitle-list').replaceChildren(...visible.map(subtitleRow));
  byId('editor-count').textContent = previewData ? visible.length + ' / ' + all.length : '';
  const empty = byId('editor-empty');
  empty.hidden = visible.length > 0;
  empty.textContent = previewData ? '没有符合当前筛选条件的字幕。' : '打开已完成翻译的工作区即可逐条校对。';
  updateControls();
  requestAnimationFrame(resizeAllCues);
}

function subtitleRow(unit) {
  const row = node('li', undefined, 'subtitle-row');
  const issues = issuesById.get(unit.id) ?? [];
  row.classList.toggle('has-issues', issues.length > 0);
  row.classList.toggle('is-active', activeIndices.includes(unit.index));
  row.classList.toggle('is-dirty', dirtyEdits.has(unit.index));

  const head = node('div', undefined, 'cue-head');
  const time = button(formatTimestamp(unit.start_ms) + ' → ' + formatTimestamp(unit.end_ms),
    () => engine.selectUnit(unit), 'cue-time');
  const meta = node('div', undefined, 'cue-head-meta');
  meta.append(node('span', '已修改', 'dirty-pill'), node('span', '第 ' + (unit.index + 1) + ' 条', 'cue-index mono'));
  head.append(time, meta);

  const editor = node('textarea', undefined, 'cue-input');
  editor.rows = 1;
  editor.disabled = workspaceBusy;
  editor.setAttribute('aria-label', '第 ' + (unit.index + 1) + ' 条简体中文译文');
  editor.value = dirtyEdits.get(unit.index) ?? unit.text;
  editor.addEventListener('input', () => {
    autoResize(editor);
    if (editor.value === unit.text) dirtyEdits.delete(unit.index);
    else dirtyEdits.set(unit.index, editor.value);
    row.classList.toggle('is-dirty', dirtyEdits.has(unit.index));
    updateControls();
  });

  row.append(head, node('p', unit.source_text, 'cue-source'), editor);
  if (issues.length) {
    const badges = node('ul', undefined, 'list qc-issues');
    badges.append(...issues.map(issueBadge));
    row.append(badges);
  }
  editorRows.set(unit.index, row);
  return row;
}

async function saveEdits() {
  if (!workspace || !dirtyEdits.size) return;
  if ([...dirtyEdits.values()].some(text => !text.trim())) throw new Error('译文不能为空。');
  await workspaceAction(async () => {
    stopPreview();
    const result = await api('/api/workspace/translations', {
      method: 'PATCH', body: { target_path: workspace.target_path, edits: Object.fromEntries(dirtyEdits) },
    });
    for (const [index, text] of dirtyEdits) previewData.units[index].text = text;
    dirtyEdits.clear();
    workspace.qc = result.qc;
    displayQc(result.qc);
    renderEditor();
    notify('已保存 ' + result.updated_count + ' 条译文。');
    await refreshPreview();
  });
}

async function exportSubtitles() {
  const options = values(previewForm, renderFields);
  await workspaceAction(async () => {
    const result = await api('/api/workspace/render', {
      method: 'POST', body: { target_path: workspace.target_path, ...options },
    });
    extraOutputs = [...new Set([...extraOutputs, ...Object.values(result.outputs)])];
    notify('已导出 ' + Object.keys(result.outputs).length + ' 个字幕文件。');
    displayWorkspace(await api('/api/workspace', { query: { path: workspace.target_path } }));
    browse();
  });
}

const WORKSPACE_CLEAN_URL = '/api/workspace/clean';
const DIRECTORY_CLEAN_URL = '/api/files/clean-caches';
let cleanPlan = null;
let cleanBusy = false;

function parentDir(path) {
  return path.split('/').slice(0, -1).join('/');
}

function formatBytes(bytes) {
  const units = ['B', 'KB', 'MB', 'GB'];
  let unit = 0;
  while (bytes >= 1024 && unit < units.length - 1) {
    bytes /= 1024;
    unit += 1;
  }
  return Number(bytes.toFixed(1)) + ' ' + units[unit];
}

function cacheSummary(item) {
  return item.file_count + ' 个文件 · ' + formatBytes(item.total_bytes);
}

function directoryHasUnsavedEdits(path) {
  return dirtyEdits.size > 0 && workspace && parentDir(workspace.work_dir) === path;
}

function updateCleanControls() {
  const unavailable = workspaceBusy || cleanBusy;
  const workspaceUnavailable = unavailable || !workspace?.manifest || dirtyEdits.size > 0;
  for (const id of ['open-clean', 'clean-workspace-quick', 'clean-layer', 'clean-preview']) {
    byId(id).disabled = workspaceUnavailable;
  }
  byId('open-dir-clean').disabled = byId('clean-directory-quick').disabled = unavailable;
  for (const id of ['close-clean', 'cancel-clean', 'clean-check']) byId(id).disabled = cleanBusy;
  byId('clean-target').textContent = workspace?.manifest ? workspace.work_dir : '请先打开包含缓存的视频';
  byId('clean-dir-target').textContent = directory || '根目录';
  const planUnavailable = cleanPlan?.url === DIRECTORY_CLEAN_URL ?
    cleanPlan.body.path !== directory || directoryHasUnsavedEdits(cleanPlan.body.path) :
    workspaceUnavailable || cleanPlan?.body.target_path !== workspace?.target_path;
  byId('confirm-clean').disabled = unavailable || !cleanPlan || planUnavailable || !byId('clean-check').checked;
}

function showCleanReview(message, rows = [], plan = null) {
  cleanPlan = plan;
  byId('clean-review').hidden = false;
  byId('clean-result').textContent = message;
  byId('clean-paths').hidden = !rows.length;
  byId('clean-paths').replaceChildren(...rows.map(row => node('li', row)));
  byId('clean-check-label').hidden = !plan;
  byId('clean-check').checked = false;
}

function openCleanDialog() {
  cleanPlan = null;
  byId('clean-review').hidden = true;
  byId('clean-layer').value = 'l4';
  byId('clean-advanced').open = false;
  updateCleanControls();
  byId('clean-dialog').showModal();
}

async function cleanAction(handler) {
  if (cleanBusy) return;
  cleanBusy = true;
  updateCleanControls();
  try {
    await handler();
  } catch (error) {
    showCleanReview(error.message);
  } finally {
    cleanBusy = false;
    updateCleanControls();
  }
}

function postCleanup(url, body, dryRun) {
  return api(url, { method: 'POST', body: { ...body, dry_run: dryRun, confirm: !dryRun } });
}

async function previewCleanup(layer, quick = false) {
  await cleanAction(async () => {
    showCleanReview('正在检查临时缓存…');
    const { target_path, work_dir } = workspace;
    const body = { target_path, layer, all: layer === 'all' };
    const { paths } = await postCleanup(WORKSPACE_CLEAN_URL, body, true);
    if (!paths.length) {
      showCleanReview('没有可清理的临时缓存。');
      return;
    }
    let message = '以下路径将被删除';
    if (quick) {
      const { work_dirs } = await postCleanup(DIRECTORY_CLEAN_URL, { path: parentDir(work_dir) }, true);
      const item = work_dirs.find(entry => entry.path === work_dir);
      message = item ? '即将清理 ' + cacheSummary(item) + '。' : '暂时无法统计缓存的文件数量与大小。';
    }
    showCleanReview(message, paths, { url: WORKSPACE_CLEAN_URL, body });
  });
}

async function previewDirectoryCleanup() {
  await cleanAction(async () => {
    showCleanReview('正在统计当前目录的临时缓存…');
    const body = { path: directory };
    const { work_dirs, total_count, total_files, total_bytes } = await postCleanup(DIRECTORY_CLEAN_URL, body, true);
    if (!total_count) {
      showCleanReview('当前目录没有可清理的临时缓存');
      return;
    }
    const summary = '共 ' + total_count + ' 个缓存目录 · ' + cacheSummary({ file_count: total_files, total_bytes });
    const rows = work_dirs.map(item => item.name + ' · ' + cacheSummary(item));
    if (directoryHasUnsavedEdits(body.path)) {
      showCleanReview(summary + '。请先保存或放弃当前字幕修改。', rows);
      return;
    }
    showCleanReview(summary, rows, { url: DIRECTORY_CLEAN_URL, body });
  });
}

async function refreshCleanedWorkspace(deletedDirectories) {
  stopPreview();
  if (!deletedDirectories.includes(workspace.target_path)) {
    try {
      const path = workspace.target_path;
      displayWorkspace(await api('/api/workspace', { query: { path } }));
      applyPreview(null);
      await refreshPreview();
      return;
    } catch (error) {
      notify(error.message, 'bad');
    }
  }
  workspace = null;
  extraOutputs = [];
  byId('cue-search').value = '';
  engine.setMedia(null);
  setWorkspaceLoaded(false);
  highlightSelectedFile();
  showCurrentCue();
  applyPreview(null);
  byId('preview-status').textContent = '';
}

async function confirmCleanup() {
  if (byId('confirm-clean').disabled) return;
  const { url, body } = cleanPlan;
  await cleanAction(() => workspaceAction(async () => {
    const result = await postCleanup(url, body, false);
    const batch = url === DIRECTORY_CLEAN_URL;
    const deletedDirectories = batch ? result.deleted.map(item => item.path) : body.all ? result.paths : [];
    cleanPlan = null;
    byId('clean-dialog').close();
    if (batch) {
      const skipped = result.skipped_locked.length;
      notify('已清理 ' + result.total_count + ' 个缓存目录，释放 ' + formatBytes(result.total_bytes) +
        (skipped ? '，跳过 ' + skipped + ' 个占用中的目录。' : '。'));
    } else {
      notify(body.all ? '已清理当前工作区的临时缓存。' : '已清理 ' + result.paths.length + ' 个缓存路径。');
    }

    const removedDirectory = deletedDirectories.find(path => directory === path || directory.startsWith(path + '/'));
    const filesRefresh = browse(removedDirectory ? parentDir(removedDirectory) : directory);
    if (workspace && (!batch || deletedDirectories.includes(workspace.work_dir))) {
      await refreshCleanedWorkspace(deletedDirectories);
    }
    await Promise.all([filesRefresh, refreshJobs({ force: true })]);
  }));
}

let backend = 'ollama';
let modelRequest;
let doctorRequest;
let ollamaModelEdited = false;
const modelByBackend = { ollama: '', openai: '' };

function endpointOptions() {
  return values(runForm, [backend === 'ollama' ? 'ollama_url' : 'openai_base_url']);
}

function showModelError(message) {
  const input = runForm.elements.namedItem('model');
  const errorEl = byId('model-error');
  input.classList.add('is-invalid');
  input.setAttribute('aria-invalid', 'true');
  errorEl.textContent = message;
  errorEl.hidden = false;
}

function clearModelError() {
  const input = runForm.elements.namedItem('model');
  const errorEl = byId('model-error');
  input.classList.remove('is-invalid');
  input.removeAttribute('aria-invalid');
  errorEl.textContent = '';
  errorEl.hidden = true;
}

async function loadModels({ autoFillIfEmpty = false } = {}) {
  modelRequest?.abort();
  const request = new AbortController();
  modelRequest = request;
  const status = byId('models-status');
  status.textContent = '正在检测本机 Ollama 模型…';
  try {
    const data = await api('/api/ollama/models', { query: endpointOptions(), signal: request.signal });
    if (modelRequest !== request || backend !== 'ollama') return;
    const picker = byId('ollama-models');
    picker.replaceChildren(node('option', '选择已安装模型'));
    picker.firstElementChild.value = '';
    for (const name of data.models) {
      const option = node('option', name);
      option.value = name;
      picker.append(option);
    }
    const model = runForm.elements.namedItem('model');
    if ((!ollamaModelEdited || autoFillIfEmpty) && !model.value.trim()) {
      const fallback = data.configured_model || data.models[0] || '';
      if (fallback) {
        model.value = fallback;
        clearModelError();
      }
    }
    picker.value = data.models.includes(model.value) ? model.value : '';
    const recommendedNote = data.recommended ? ' · 推荐 ' + data.recommended : '';
    if (!data.reachable) {
      status.textContent = 'Ollama 不可达：' + (localizeDoctorText(data.error) || '请确认服务已启动') + recommendedNote;
    } else if (data.models.length) {
      status.textContent = '已检测到 ' + data.models.length + ' 个已安装模型' + recommendedNote;
    } else {
      status.textContent = '未检测到已安装的 Ollama 模型，请先拉取模型' + (data.recommended ? '（推荐 ' + data.recommended + '）' : '');
    }
  } catch (error) {
    if (modelRequest === request && !request.signal.aborted) status.textContent = localizeDoctorText(error.message);
  }
}

const boolLabel = value => value === true ? '是' : value === false ? '否' : '未知';

function localizeDoctorText(text) {
  if (!text) return '';
  const raw = String(text).trim();
  let match = raw.match(/^Executable not found:\s*(.+?)\.\s*Check the path or PATH\.$/i);
  if (match) {
    const target = match[1].trim();
    return target === '[PATH]' ?
      '未找到指定的 whisper-cli 可执行文件，请检查环境变量路径或系统 PATH' :
      '未找到可执行文件 ' + target + '，请检查安装路径或将其加入系统 PATH';
  }
  match = raw.match(/^Model file\s+(\S+)\s+not found\.\s*Place it in\s+(.+?)\s+or set\s+\S+\s+or\s+(\S+)\.$/i);
  if (match) {
    const [, filename, dir, envVar] = match;
    const placeHint = dir.includes('[PATH]') ? '默认 models 目录' : dir;
    return '未找到模型文件 ' + filename + '，请放入 ' + placeHint + '，或设置环境变量 ' + envVar;
  }
  match = raw.match(/^Model file not found:\s*(.+?)\.\s*Check\s+(\S+)\.$/i);
  if (match) {
    return '未找到指定的模型文件，请检查环境变量 ' + match[2] + ' 对应的文件是否存在';
  }
  if (/Set LLAMA_ARG_CACHE_RAM=0 in the Ollama service environment/i.test(raw)) {
    return '建议在 Ollama 服务环境中设置 LLAMA_ARG_CACHE_RAM=0（避免内存争抢）';
  }
  if (/Set --openai-base-url or SUBJA_OPENAI_BASE_URL/i.test(raw)) {
    return '未配置接口地址（请设置环境变量 SUBJA_OPENAI_BASE_URL 或在任务表单中填写）';
  }
  match = raw.match(/^(\S+)\s+requires an HTTP\(S\) base URL without credentials\.$/i);
  if (match) {
    return match[1] + ' 需填写有效的网络服务地址，且不能包含账号或密码';
  }
  if (/Use the OpenAI endpoint associated with the configured/i.test(raw)) {
    return '当前已配置环境变量密钥，请使用与之对应的 OpenAI 兼容接口地址';
  }
  if (/lacks the subtitles filter/i.test(raw)) {
    return '当前 FFmpeg 缺少 libass 字幕滤镜，无法压制硬字幕';
  }
  match = raw.match(/^(\S+)\s+exited with status\s+(\d+)\.\s*(.*)$/i);
  if (match) {
    return match[1] + ' 检测异常（退出码 ' + match[2] + '）' + (match[3] ? '：' + match[3] : '');
  }
  if (/connection refused|all connection attempts failed|connecterror/i.test(raw)) {
    return '无法连接到本地或远程服务（请确认服务已启动且地址端口正确）';
  }
  if (/timed?\s*out/i.test(raw)) {
    return '连接超时（请检查服务状态或网络连通性）';
  }
  if (/name or service not known|nodename nor servname|getaddrinfo/i.test(raw)) {
    return '无法解析服务主机地址（请检查地址拼写）';
  }
  return raw;
}

function credentialSummary(openai) {
  return '密钥已配置 ' + boolLabel(openai?.api_key_configured) +
    ' · SUBJA_OPENAI_API_KEY ' + boolLabel(openai?.SUBJA_OPENAI_API_KEY) +
    ' · OPENAI_API_KEY ' + boolLabel(openai?.OPENAI_API_KEY);
}

function doctorCard(label, tone, detail) {
  const card = node('div', undefined, 'doctor-card');
  const head = node('div', undefined, 'doctor-card-head');
  const labels = { good: '已就绪', warn: '待配置', muted: '可选 · 未启用' };
  const badge = node('span', labels[tone], 'doctor-badge');
  badge.dataset.tone = tone;
  head.append(node('strong', label), badge);
  card.append(head, node('p', detail, 'doctor-detail'));
  return card;
}

function showDoctorReport(data) {
  const report = byId('doctor-report');
  report.replaceChildren();
  const labels = {
    ffmpeg: 'FFmpeg', ffprobe: 'FFprobe', whisper_cli: 'whisper-cli',
    whisper_model: 'Whisper 模型', vad_model: 'VAD 模型',
  };
  for (const [key, label] of Object.entries(labels)) {
    const entry = data[key];
    if (!entry) continue;
    let details = entry.available ? '可用' : localizeDoctorText(entry.error) || '未检测到';
    if (key === 'ffmpeg' && entry.available) {
      details += ' · 字幕滤镜 ' + (entry.subtitles_filter ? '可用' : '不可用');
      if (entry.filter_error) details += ' · ' + localizeDoctorText(entry.filter_error);
    }
    report.append(doctorCard(label, entry.available ? 'good' : 'warn', details));
  }
  const ollamaReady = Boolean(data.ollama?.reachable);
  for (const [key, label] of [['ollama', 'Ollama'], ['openai', 'OpenAI 兼容']]) {
    const entry = data[key];
    if (!entry) continue;
    if (key === 'openai' && ollamaReady && !entry.configured && !entry.reachable) {
      report.append(doctorCard(label, 'muted', credentialSummary(entry)));
      continue;
    }
    const details = [
      entry.reachable ? '服务可达' : '服务不可达',
      entry.url,
      entry.status_code ? 'HTTP ' + entry.status_code : '',
      localizeDoctorText(entry.error),
      localizeDoctorText(entry.hint),
    ];
    if (key === 'openai') details.push(credentialSummary(entry));
    report.append(doctorCard(label, entry.reachable ? 'good' : 'warn', details.filter(Boolean).join(' · ')));
  }
  if (data.cjk_font?.name) {
    report.append(doctorCard('中文字体', 'good', data.cjk_font.name + ' · 缩放 ' + data.cjk_font.scale + '×'));
  }

  const whisperMissing = !data.whisper_cli?.available || !data.whisper_model?.available || !data.vad_model?.available;
  const backendOk = ollamaReady || Boolean(data.openai?.reachable);
  const guide = byId('whisper-guide');
  guide.hidden = false;
  guide.classList.toggle('is-ready', !whisperMissing && backendOk && Boolean(data.ollama?.cache_ram_disabled));
  const coreOk = Boolean(data.ffmpeg?.available && data.ffprobe?.available);
  byId('doctor-dot').dataset.state = coreOk && !whisperMissing && backendOk ? 'good' : 'warn';
}

async function loadDoctor() {
  doctorRequest?.abort();
  const request = new AbortController();
  doctorRequest = request;
  const status = byId('doctor-status');
  const credentials = byId('credential-status');
  status.textContent = '正在检查本地环境和翻译后端…';
  credentials.textContent = '正在读取密钥配置状态…';
  try {
    const data = await api('/api/doctor', { query: endpointOptions(), signal: request.signal });
    if (doctorRequest !== request) return;
    showDoctorReport(data);
    credentials.textContent = credentialSummary(data.openai);
    status.textContent = '检查完成';
  } catch (error) {
    if (doctorRequest !== request) return;
    byId('doctor-dot').dataset.state = 'warn';
    status.textContent = error.message;
    credentials.textContent = '无法读取密钥配置状态 · ' + error.message;
  }
}

function switchBackend() {
  const model = runForm.elements.namedItem('model');
  clearModelError();
  modelByBackend[backend] = model.value;
  backend = runForm.elements.namedItem('backend').value;
  model.value = modelByBackend[backend];
  byId('ollama-settings').hidden = backend !== 'ollama';
  byId('openai-settings').hidden = backend !== 'openai';
  if (backend === 'ollama') loadModels();
  else {
    modelRequest?.abort();
    loadDoctor();
  }
}

const stageOrder = Object.keys(stages);
const jobs = new Map();
const jobRows = new Map();
const jobStreams = new Map();
const cancellingJobs = new Set();
let jobPoll;
let jobsRequest;
let pageActive = true;
let submittingRun = false;
let lastJobsStateSignature = '';
const isActive = job => job.status === 'queued' || job.status === 'running';
const jobUrl = job => '/api/jobs/' + encodeURIComponent(job.job_id);

function workspaceMediaRelPath() {
  if (!workspace) return '';
  const target = workspace.target_path;
  if (videoPath.test(target) || /\.srt$/i.test(target)) return normalizeTargetPath(target);
  const input = workspace.manifest?.input?.path || target.replace(/\.work$/, '');
  return normalizeTargetPath(input);
}

function workspaceDiskStage(normPath) {
  if (!workspace || !normPath || workspaceMediaRelPath() !== normPath) return null;
  if ((workspace.outputs || []).some(item => item.endsWith('.subja.mp4'))) return 'burned';
  if (workspace.layers?.l3_translate?.complete || workspace.layers?.l4_render?.complete) return 'translated';
  return 'none';
}

function findJobForTarget(normPath) {
  if (!normPath) return null;
  for (const job of jobs.values()) {
    if (normalizeTargetPath(job.target) === normPath) return job;
  }
  return null;
}

function deriveMediaState(path, diskStageOverride) {
  const normPath = normalizeTargetPath(path);
  const job = findJobForTarget(normPath);
  if (job) {
    if (job.status === 'queued') {
      return { code: 'queued', label: '排队中', tone: 'active', active: true, completed: false, job };
    }
    if (job.status === 'running') {
      if (job.kind === 'burn') {
        return { code: 'burning', label: '压制中', tone: 'active', active: true, completed: false, job };
      }
      return { code: 'translating', label: '翻译中', tone: 'active', active: true, completed: false, job };
    }
    if (job.status === 'failed') {
      return { code: 'failed', label: '失败', tone: 'bad', active: false, completed: false, job };
    }
    if (job.status === 'cancelled') {
      return { code: 'cancelled', label: '已取消', tone: 'muted', active: false, completed: false, job };
    }
    if (job.status === 'completed') {
      if (job.kind === 'burn' || Boolean(job.result?.burned_video)) {
        return { code: 'burned', label: '已压制', tone: 'good', active: false, completed: true, job };
      }
      return { code: 'translated', label: '已翻译', tone: 'good', active: false, completed: true, job };
    }
  }
  const disk = diskStageOverride ?? diskStageByPath.get(normPath) ?? workspaceDiskStage(normPath) ?? 'none';
  if (disk === 'burned') {
    return { code: 'burned', label: '已压制', tone: 'good', active: false, completed: true, job: null };
  }
  if (disk === 'translated') {
    return { code: 'translated', label: '已翻译', tone: 'good', active: false, completed: true, job: null };
  }
  return { code: 'none', label: '未开始', tone: 'none', active: false, completed: false, job: null };
}

function selectedRunTarget() {
  const inputPath = runForm.elements.namedItem('input_path').value.trim();
  const fromSrt = runForm.elements.namedItem('from_srt').value.trim();
  return normalizeTargetPath(inputPath || fromSrt);
}

function updateRunFormState() {
  const submit = byId('run-submit');
  const notice = byId('run-target-notice');
  const target = selectedRunTarget();
  const state = target ? deriveMediaState(target) : null;
  const locked = Boolean(state?.active);
  submit.disabled = submittingRun || locked;
  if (locked) {
    notice.textContent = '该视频正在处理中，请等待完成或取消';
    notice.hidden = false;
  } else {
    notice.textContent = '';
    notice.hidden = true;
  }
}

function jobsStateSignature() {
  return [...jobs.values()]
    .map(job => normalizeTargetPath(job.target) + ':' + job.kind + ':' + job.status + ':' + (job.result?.burned_video ? 1 : 0))
    .sort()
    .join('|');
}

function syncMediaStates() {
  const signature = jobsStateSignature();
  if (signature !== lastJobsStateSignature) {
    lastJobsStateSignature = signature;
    renderFileList();
  }
  updateRunFormState();
  updateControls();
}

function closeStream(id) {
  jobStreams.get(id)?.close();
  jobStreams.delete(id);
}

function closeStreams() {
  for (const id of jobStreams.keys()) closeStream(id);
}

function removeJobLocal(id) {
  closeStream(id);
  cancellingJobs.delete(id);
  jobs.delete(id);
  jobRows.get(id)?.remove();
  jobRows.delete(id);
}

function syncStreams() {
  if (!pageActive) return;
  for (const job of jobs.values()) {
    const id = job.job_id;
    if (!isActive(job) || jobStreams.has(id)) continue;
    const stream = new EventSource(jobUrl(job) + '/events');
    jobStreams.set(id, stream);
    const onEvent = event => {
      if (jobStreams.get(id) !== stream) return;
      try {
        updateJob(JSON.parse(event.data));
        if (event.type === 'done') {
          closeStream(id);
          browse();
        }
      } catch {
        closeStream(id);
      }
    };
    stream.addEventListener('progress', onEvent);
    stream.addEventListener('done', onEvent);
    stream.addEventListener('error', () => {
      if (jobStreams.get(id) === stream) closeStream(id);
    });
  }
}

function localizeJobError(text) {
  if (!text) return '';
  const raw = String(text).trim();
  if (/Specify a translation model/i.test(raw)) return MODEL_REQUIRED_MSG;
  if (/Specify an input video or --from-srt/i.test(raw)) return '请选择视频文件或导入已有 SRT 字幕。';
  if (/--burn requires an existing video file/i.test(raw)) return '压制硬字幕需要指定有效的本地视频文件。';
  if (/--burn requires a video file with a valid video stream/i.test(raw)) return '该视频文件缺少有效的视频轨，无法压制硬字幕。';
  const missingInput = raw.match(/^Input file does not exist:\s*(.+)$/i);
  if (missingInput) return '找不到输入文件：' + missingInput[1];
  if (/Missing(?: or invalid)? L3 translations/i.test(raw)) return '缺少有效的 L3 翻译结果，请先运行翻译任务。';
  if (/ASS file is missing/i.test(raw)) return '找不到 ASS 字幕文件，请先导出字幕。';
  return localizeDoctorText(raw);
}

function localizeJobMessage(text) {
  if (!text) return '';
  const raw = String(text).trim();
  const map = {
    'Extracting audio track': '正在提取音频轨…',
    'Running Whisper speech recognition': '正在运行 Whisper 语音识别…',
    'ASR ready.': '语音识别已就绪。',
    'Source cues ready.': '切轴与字幕分段已就绪。',
    'Subtitles exported.': '字幕已导出。',
    'Burning hard subtitles': '正在压制硬字幕…',
    'Video encoded.': '视频压制完成。',
    'Job cancelled.': '任务已取消。',
  };
  if (map[raw]) return map[raw];
  const batchMatch = raw.match(/^Translating batch\s+(\d+)\/(\d+)/i);
  if (batchMatch) return '正在翻译第 ' + batchMatch[1] + ' / ' + batchMatch[2] + ' 批…';
  return raw;
}

function jobDisplayState(job) {
  if (job.status === 'queued') return ['排队中', 'active'];
  if (job.status === 'running') return [job.kind === 'burn' ? '压制中' : '翻译中', 'active'];
  if (job.status === 'completed') {
    return [job.kind === 'burn' || job.result?.burned_video ? '已压制' : '已翻译', 'good'];
  }
  if (job.status === 'failed') return ['失败', 'bad'];
  if (job.status === 'cancelled') return ['已取消', 'muted'];
  return [job.status, 'muted'];
}

function jobRow(job) {
  const row = node('li', undefined, 'job-card');
  const title = node('div', undefined, 'job-title');
  const [stateLabel, stateTone] = jobDisplayState(job);
  const state = node('span', stateLabel, 'job-state');
  if (stateTone !== 'active') state.dataset.tone = stateTone;
  const titleRight = node('div', undefined, 'job-title-right');
  titleRight.append(state);
  if (job.status === 'failed' || job.status === 'cancelled') {
    const dismissBtn = button('×', action(() => dismissJob(job)), 'job-dismiss-btn');
    dismissBtn.setAttribute('aria-label', '清除记录');
    dismissBtn.title = '清除此状态记录';
    titleRight.append(dismissBtn);
  }
  title.append(node('strong', job.target), titleRight);
  row.append(title);

  const meta = node('div', undefined, 'job-meta');
  meta.append(node('span', job.kind === 'burn' ? '压制' : '翻译', 'job-tag'));
  if (job.cache_hit) {
    const hit = node('span', '缓存命中', 'job-tag');
    hit.dataset.tone = 'good';
    meta.append(hit);
  }
  row.append(meta);

  if (job.stage || job.status === 'running') {
    const section = node('div', undefined, 'job-progress');
    const head = node('div', undefined, 'job-progress-head');
    const stageLabel = (stages[job.stage] ?? job.stage) || '正在启动';
    head.append(node('span', stageLabel));
    const track = node('div', undefined, 'progress-track');
    track.setAttribute('role', 'progressbar');
    track.setAttribute('aria-label', stageLabel);
    const fill = node('div', undefined, 'progress-fill');
    if (job.total > 0) {
      const pct = Math.min(100, Math.max(0, Math.round((job.current / job.total) * 100)));
      track.setAttribute('aria-valuemin', '0');
      track.setAttribute('aria-valuemax', String(job.total));
      track.setAttribute('aria-valuenow', String(job.current));
      fill.style.width = pct + '%';
      head.append(node('span', job.current + ' / ' + job.total + ' (' + pct + '%)', 'mono'));
    } else if (isActive(job)) {
      fill.classList.add('is-indeterminate');
    } else {
      fill.style.width = '100%';
    }
    track.append(fill);
    section.append(head, track);
    row.append(section);
  }

  if (job.message) {
    const msg = node('p', localizeJobMessage(job.message), 'muted job-log');
    if (msg.textContent !== job.message) msg.title = job.message;
    row.append(msg);
  }
  if (job.error) {
    const localized = localizeJobError(job.error);
    const error = node('p', localized, 'job-log');
    if (localized !== job.error) error.title = job.error;
    error.dataset.tone = 'bad';
    row.append(error);
  }
  if (job.result?.burned_video) row.append(node('p', job.result.burned_video, 'muted job-log mono'));

  const buttons = node('div', undefined, 'actions');
  if (isActive(job)) {
    const pending = cancellingJobs.has(job.job_id);
    const cancel = button(pending ? '已请求取消' : '取消任务', action(() => cancelJob(job)), 'btn-ghost');
    cancel.disabled = pending;
    buttons.append(cancel);
  } else if (job.status === 'completed') {
    buttons.append(button('打开工作区', action(() => openWorkspace(job.result?.work_dir || job.target)), 'pill-btn'));
  }
  if (buttons.childElementCount) row.append(buttons);
  return row;
}

function drawJob(job) {
  const previous = jobRows.get(job.job_id);
  const row = jobRow(job);
  if (previous) previous.replaceWith(row);
  else byId('jobs-list').prepend(row);
  jobRows.set(job.job_id, row);
}

function updateJob(job) {
  const id = job.job_id;
  const normTarget = normalizeTargetPath(job.target);
  for (const [otherId, otherJob] of [...jobs.entries()]) {
    if (otherId !== id && normalizeTargetPath(otherJob.target) === normTarget) {
      removeJobLocal(otherId);
    }
  }
  const previous = jobs.get(id);
  if (previous) {
    if (!isActive(previous) || (previous.status === 'running' && job.status === 'queued')) return;
    if (job.status === 'running') {
      const before = stageOrder.indexOf(previous.stage);
      const after = stageOrder.indexOf(job.stage);
      if (after < before || (after === before && job.current < previous.current)) return;
    }
    if (JSON.stringify(previous) === JSON.stringify(job)) return;
  }
  jobs.set(id, job);
  if (!isActive(job)) {
    closeStream(id);
    cancellingJobs.delete(id);
  }
  drawJob(job);
  updateJobCount();
  syncMediaStates();
}

function updateJobCount() {
  const list = [...jobs.values()];
  const running = list.filter(job => job.status === 'running').length;
  const queued = list.filter(job => job.status === 'queued').length;
  const activeTotal = running + queued;
  const badge = byId('job-count');
  badge.textContent = String(activeTotal);
  badge.hidden = activeTotal === 0;
  badge.classList.toggle('is-running', running > 0);
  badge.title = '运行 ' + running + ' · 排队 ' + queued;
  const status = byId('queue-status');
  status.textContent = '队列为空，可从左侧创建新任务。';
  status.hidden = list.length > 0;
}

async function refreshJobs({ force = false } = {}) {
  if (!pageActive) return;
  if (force) {
    jobsRequest?.abort();
    jobsRequest = null;
  } else if (jobsRequest) {
    return;
  }
  const request = new AbortController();
  jobsRequest = request;
  const previousIds = [...jobs.keys()];
  try {
    const list = await api('/api/jobs', { signal: request.signal });
    if (request.signal.aborted) return;
    const ids = new Set(list.map(job => job.job_id));
    for (const id of previousIds) {
      if (ids.has(id)) continue;
      removeJobLocal(id);
    }
    for (const job of list.reverse()) updateJob(job);
    updateJobCount();
    syncMediaStates();
    syncStreams();
  } catch (error) {
    if (!request.signal.aborted) {
      byId('queue-status').hidden = false;
      byId('queue-status').textContent = error.message;
    }
  } finally {
    if (jobsRequest === request) jobsRequest = null;
  }
}

async function dismissJob(job) {
  try {
    await api(jobUrl(job), { method: 'DELETE' });
  } catch (error) {
    if (error.status !== 404) throw error;
  }
  removeJobLocal(job.job_id);
  updateJobCount();
  syncMediaStates();
  await browse();
}

async function cancelJob(job) {
  const id = job.job_id;
  if (cancellingJobs.has(id)) return;
  cancellingJobs.add(id);
  drawJob(jobs.get(id));
  try {
    const result = await api(jobUrl(job) + '/cancel', { method: 'POST', body: {} });
    updateJob(result);
  } catch (error) {
    cancellingJobs.delete(id);
    if (jobs.has(id)) drawJob(jobs.get(id));
    throw error;
  }
}

let rerunResolver = null;
function closeRerunDialog(confirmed) {
  const dialog = byId('rerun-dialog');
  if (dialog.open) dialog.close(confirmed ? 'confirm' : 'cancel');
}

function confirmRerun(target, state) {
  const dialog = byId('rerun-dialog');
  byId('rerun-message').textContent = state.code === 'burned' ?
    '该视频已完成翻译并压制，确定要重新运行吗？' :
    '该视频已完成翻译，确定要重新运行吗？';
  byId('rerun-target').textContent = target;
  if (rerunResolver) {
    const prev = rerunResolver;
    rerunResolver = null;
    prev(false);
  }
  return new Promise(resolve => {
    rerunResolver = resolve;
    dialog.showModal();
    byId('confirm-rerun').focus();
  });
}

async function submitJob(kind, body) {
  try {
    const result = await api('/api/jobs/' + kind, { method: 'POST', body });
    updateJob(result);
    showView('jobs');
    syncStreams();
    notify('任务已加入队列。');
  } catch (error) {
    if (error.status === 409) void refreshJobs({ force: true });
    throw error;
  }
}

async function submitRun() {
  const fields = [
    'input_path', 'from_srt', 'language', 'mode', 'backend', 'model', 'batch_size',
    'glossary_path', 'asr_prompt', 'threads', 'out_dir', 'burn', 'force_asr', 'force_translate',
    ...(backend === 'ollama' ? ['unload_after'] : ['reasoning_effort']),
    ...renderFields,
  ];
  const body = { ...values(runForm, fields), ...endpointOptions() };
  const modelInput = runForm.elements.namedItem('model');
  if (!modelInput.value.trim()) {
    showModelError(MODEL_REQUIRED_MSG);
    modelInput.focus();
    modelInput.scrollIntoView?.({ block: 'center', behavior: 'smooth' });
    return;
  }
  clearModelError();
  if (!body.input_path && !body.from_srt) throw new Error('请选择视频或导入 SRT。');
  const target = normalizeTargetPath(body.input_path || body.from_srt);
  const state = deriveMediaState(target);
  if (state.active) {
    updateRunFormState();
    throw new Error('该视频正在处理中，请等待完成或取消');
  }
  if (state.completed && !(await confirmRerun(target, state))) return;
  submittingRun = true;
  updateRunFormState();
  try {
    await submitJob('run', body);
  } finally {
    submittingRun = false;
    updateRunFormState();
  }
}

async function submitBurn() {
  const video = burnVideo();
  if (!video) return;
  if (deriveMediaState(video).active) {
    updateControls();
    throw new Error('该视频正在处理中，请等待当前任务完成或取消');
  }
  const body = { video_path: video, ...values(burnForm, ['crf', 'preset', 'out_path']) };
  await workspaceAction(async () => {
    await submitJob('burn', body);
    byId('burn-dialog').close();
  });
}

function startQueue() {
  pageActive = true;
  refreshJobs();
  clearInterval(jobPoll);
  jobPoll = setInterval(refreshJobs, 4000);
}

// Theme & sidebar preferences
let currentTheme = readPref(THEME_KEY) === 'light' ? 'light' : 'dark';
applyTheme(currentTheme);
byId('toggle-theme').addEventListener('click', () => {
  currentTheme = currentTheme === 'light' ? 'dark' : 'light';
  writePref(THEME_KEY, currentTheme);
  applyTheme(currentTheme);
});

let sidebarCollapsed = readPref(SIDEBAR_KEY) === '1';
applySidebarState(sidebarCollapsed);
byId('toggle-sidebar').addEventListener('click', () => {
  sidebarCollapsed = !sidebarCollapsed;
  writePref(SIDEBAR_KEY, sidebarCollapsed ? '1' : '0');
  applySidebarState(sidebarCollapsed);
  requestAnimationFrame(() => engine.resize());
});

// Topbar & navigation
byId('show-workspace').addEventListener('click', () => showView('workspace'));
byId('show-jobs').addEventListener('click', () => showView('jobs'));
byId('empty-new-job').addEventListener('click', () => showView('jobs'));
byId('refresh-files').addEventListener('click', () => browse());
byId('toggle-work-dirs').checked = showWorkDirs;
byId('toggle-work-dirs').addEventListener('change', event => {
  showWorkDirs = event.target.checked;
  writePref(SHOW_WORK_DIRS_KEY, showWorkDirs ? '1' : '0');
  renderFileList();
});
byId('refresh-workspace').addEventListener('click', action(() => openWorkspace(workspace.target_path)));
byId('toggle-fullwindow').addEventListener('click', () => setFullwindow(!fullwindow));

// Typesetting controls & segmented pills
previewForm.addEventListener('submit', event => event.preventDefault());
previewForm.addEventListener('input', () => {
  stopPreview();
  previewTimer = setTimeout(refreshPreview, 250);
});
for (const btn of previewForm.querySelectorAll('[data-style-value]')) {
  btn.addEventListener('click', () => {
    if (byId('preview-fields').disabled) return;
    previewForm.elements.namedItem('style').value = btn.dataset.styleValue;
    syncPreviewPills();
    stopPreview();
    refreshPreview();
  });
}
for (const btn of previewForm.querySelectorAll('[data-format-value]')) {
  btn.addEventListener('click', () => {
    if (byId('preview-fields').disabled) return;
    previewForm.elements.namedItem('srt_format').value = btn.dataset.formatValue;
    syncPreviewPills();
    stopPreview();
    refreshPreview();
  });
}
byId('toggle-advanced-style').addEventListener('click', () => {
  const drawer = byId('advanced-style-drawer');
  const nextHidden = !drawer.hidden;
  drawer.hidden = nextHidden;
  byId('toggle-advanced-style').setAttribute('aria-expanded', String(!nextHidden));
});

// Studio editor & QC filters
byId('cue-search').addEventListener('input', renderEditor);
for (const [id, qc] of [['filter-all', false], ['filter-qc', true]]) {
  byId(id).addEventListener('click', () => {
    onlyQc = qc;
    byId('filter-all').setAttribute('aria-pressed', String(!qc));
    byId('filter-qc').setAttribute('aria-pressed', String(qc));
    renderEditor();
  });
}
byId('save-edits').addEventListener('click', action(saveEdits));
byId('discard-edits').addEventListener('click', () => {
  dirtyEdits.clear();
  renderEditor();
});

// Actions & dialogs
byId('export-subtitles').addEventListener('click', action(exportSubtitles));
byId('open-burn').addEventListener('click', () => byId('burn-dialog').showModal());
byId('cancel-burn').addEventListener('click', () => byId('burn-dialog').close());
byId('open-clean').addEventListener('click', openCleanDialog);
byId('open-dir-clean').addEventListener('click', action(() => {
  openCleanDialog();
  return previewDirectoryCleanup();
}));
byId('clean-dialog').addEventListener('cancel', event => {
  if (cleanBusy) event.preventDefault();
});
byId('clean-layer').addEventListener('change', () => {
  cleanPlan = null;
  byId('clean-review').hidden = true;
  updateCleanControls();
});
byId('clean-preview').addEventListener('click', action(() => previewCleanup(byId('clean-layer').value)));
byId('clean-workspace-quick').addEventListener('click', action(() => previewCleanup('all', true)));
byId('clean-directory-quick').addEventListener('click', action(previewDirectoryCleanup));
byId('clean-check').addEventListener('change', updateCleanControls);
byId('confirm-clean').addEventListener('click', action(confirmCleanup));
byId('open-doctor').addEventListener('click', () => {
  byId('doctor-dialog').showModal();
  loadDoctor();
});
byId('refresh-doctor').addEventListener('click', loadDoctor);
byId('copy-whisper-cmd').addEventListener('click', () => {
  copyText(byId('whisper-env-cmd').textContent, '已复制环境变量配置模板');
});

// Jobs & backend controls
byId('refresh-models').addEventListener('click', () => loadModels({ autoFillIfEmpty: true }));
byId('refresh-jobs').addEventListener('click', () => refreshJobs({ force: true }));
byId('cancel-rerun').addEventListener('click', () => closeRerunDialog(false));
byId('confirm-rerun').addEventListener('click', () => closeRerunDialog(true));
byId('rerun-dialog').addEventListener('close', () => {
  const resolve = rerunResolver;
  rerunResolver = null;
  if (resolve) resolve(byId('rerun-dialog').returnValue === 'confirm');
});
for (const fieldName of ['input_path', 'from_srt']) {
  const field = runForm.elements.namedItem(fieldName);
  field.addEventListener('input', updateRunFormState);
  field.addEventListener('change', updateRunFormState);
}
runForm.elements.namedItem('backend').addEventListener('change', switchBackend);
runForm.elements.namedItem('ollama_url').addEventListener('change', () => loadModels());
runForm.elements.namedItem('openai_base_url').addEventListener('change', loadDoctor);
runForm.elements.namedItem('model').addEventListener('input', event => {
  if (event.target.value.trim()) clearModelError();
  if (backend !== 'ollama') return;
  ollamaModelEdited = true;
  const picker = byId('ollama-models');
  picker.value = [...picker.options].some(option => option.value === event.target.value) ? event.target.value : '';
});
byId('ollama-models').addEventListener('change', event => {
  ollamaModelEdited = true;
  runForm.elements.namedItem('model').value = event.target.value;
  if (event.target.value.trim()) clearModelError();
});
runForm.noValidate = true;
const setupTips = document.querySelector('#whisper-guide .setup-tips');
const modelDirectories = [
  ['Linux', '~/.local/share/subja/models/', ''],
  ['macOS', '~/Library/Application Support/subja/models/', ''],
  ['Windows', '%LOCALAPPDATA%\\subja\\models\\', '（单层目录）'],
];
const srtOnlyTip = node('li');
srtOnlyTip.append(
  node('code', 'subja'), ' 仅从系统 ', node('code', 'PATH'),
  '、下方默认模型目录或环境变量自动查找，不会读取其他软件私有路径；若仅导入已有 ',
  node('code', '.srt'), ' 字幕进行翻译，无需配置 Whisper。',
);
const modelTip = node('li');
modelTip.append(
  '如需识别本地视频语音，请将 ', node('code', 'whisper-cli'), ' 加入系统 ', node('code', 'PATH'),
  '，并将 ', node('code', 'ggml-large-v3-turbo.bin'), ' 与 ', node('code', 'ggml-silero-v6.2.0.bin'),
  ' 放入对应系统的默认自动发现目录：',
);
const envTip = node('li');
envTip.append(
  '也可使用下方环境变量手动指定 Whisper 路径，并顺手配置默认翻译模型（',
  node('code', 'SUBJA_MODEL'), '）及 Ollama 防内存争抢变量（',
  node('code', 'LLAMA_ARG_CACHE_RAM=0'), '）。',
);
const restartTip = node('li', undefined, 'setup-restart-tip');
const restartStrong = node('strong');
restartStrong.append(
  '重要提醒：修改环境变量或放入模型文件后，不能只刷新浏览器页面，必须停止并重启 ',
  node('code', 'subja web'), ' 进程（在终端按 ', node('code', 'Ctrl+C'),
  ' 或结束旧进程后重新启动），重新打开体检才会生效。',
);
restartTip.append(restartStrong);
setupTips.replaceChildren(
  srtOnlyTip,
  modelTip,
  ...modelDirectories.map(([system, path, suffix]) => {
    const tip = node('li', system + '：');
    tip.append(node('code', path));
    if (suffix) tip.append(suffix);
    return tip;
  }),
  envTip,
  restartTip,
);

burnForm.noValidate = true;
runForm.addEventListener('submit', action(submitRun));
burnForm.addEventListener('submit', action(submitBurn));

// Keyboard shortcuts (Esc exit fullwindow, Ctrl/Cmd+S save edits, Space play/pause video)
window.addEventListener('keydown', event => {
  if (document.querySelector('dialog[open]')) return;
  if (event.key === 'Escape' && fullwindow) {
    event.preventDefault();
    setFullwindow(false);
    return;
  }
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 's') {
    if (currentView !== 'workspace') return;
    event.preventDefault();
    if (dirtyEdits.size > 0 && !workspaceBusy) action(saveEdits)();
    else if (workspace) notify('当前没有未保存的修改。');
    return;
  }
  if (event.code === 'Space' && !event.ctrlKey && !event.metaKey && !event.altKey && !event.repeat) {
    if (currentView !== 'workspace' || !workspace?.media_url) return;
    const active = document.activeElement;
    if (active && (
      ['INPUT', 'TEXTAREA', 'SELECT', 'BUTTON', 'A', 'SUMMARY', 'VIDEO'].includes(active.tagName) ||
      active.isContentEditable
    )) return;
    event.preventDefault();
    const video = byId('video');
    if (video.paused) video.play().catch(() => {});
    else video.pause();
  }
});

window.addEventListener('resize', () => {
  if (currentView === 'workspace' && previewData) resizeAllCues();
});

window.addEventListener('pagehide', () => {
  pageActive = false;
  clearInterval(jobPoll);
  jobsRequest?.abort();
  jobsRequest = null;
  closeStreams();
});
window.addEventListener('pageshow', event => {
  if (event.persisted) startQueue();
});

void (async () => {
  try {
    const health = await api('/api/health');
    byId('version').textContent = 'v' + health.version;
    byId('root-name').textContent = health.root_name;
    byId('root-name').dataset.online = String(health.status === 'ok');
    byId('breadcrumbs').firstElementChild?.replaceChildren(document.createTextNode(health.root_name));
  } catch (error) {
    byId('root-name').textContent = '连接失败';
    notify(error.message, 'bad');
  }
})();
browse();
loadModels();
loadDoctor();
startQueue();
syncPreviewPills();
updateRunFormState();
updateControls();
