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
const videoPath = /\.(?:mp4|mkv|mov|webm|m4v|avi)$/i;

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
    byId('video').pause();
    syncStreams();
    refreshJobs();
  } else {
    closeStreams();
  }
}

let directory = '';
let fileRequest = 0;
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
    byId('files-list').replaceChildren(...data.entries.map(fileRow));
    status.hidden = data.entries.length > 0;
    status.textContent = '此目录中没有可用素材。';
  } catch (error) {
    if (request === fileRequest) status.textContent = error.message;
  }
}

function fileRow(entry) {
  const kinds = {
    directory: ['DIR', '目录'],
    work_dir: ['WORK', '工作区'],
    video: ['VID', entry.has_work_dir ? '视频 · 有缓存' : '视频'],
    srt: ['SRT', '字幕'],
    json: ['JSON', '术语表'],
    ass: ['ASS', '字幕'],
  };
  const [icon, description] = kinds[entry.kind];
  const fillField = { video: 'input_path', srt: 'from_srt', json: 'glossary_path' }[entry.kind];
  const row = node('li', undefined, 'file-row');
  const label = node('span');
  label.append(node('span', entry.name, 'file-name'), node('small', description, 'file-meta'));
  const open = entry.kind === 'directory' || entry.kind === 'work_dir' ?
    () => browse(entry.path) : () => openWorkspace(entry.path);
  const entryLabel = ['json', 'ass'].includes(entry.kind) ? node('span', undefined, 'file-entry') :
    button(undefined, action(open), 'file-entry');
  entryLabel.append(node('span', icon, 'file-icon'), label);
  row.append(entryLabel);
  if (entry.kind === 'work_dir') row.append(button('打开', action(() => openWorkspace(entry.path)), 'fill'));
  if (fillField) {
    const fill = button('填入', () => {
      showView('jobs');
      const input = runForm.elements.namedItem(fillField);
      input.value = entry.path;
      input.focus();
    }, 'fill');
    fill.setAttribute('aria-label', '填入任务表单：' + entry.name);
    row.append(fill);
  }
  return row;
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
const engine = new SubtitlePreviewEngine(byId('stage'), byId('video'), byId('subtitle-overlay'), markCurrent);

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
  byId('open-clean').disabled = busy || !workspace?.manifest || dirty;
  byId('burn-fields').disabled = byId('burn-submit').disabled = busy || !burnVideo();
  byId('burn-hint').textContent = burnVideo() ? '使用此视频工作区已有的 ASS。' :
    '此工作区没有视频，无法压制硬字幕。';
  byId('save-edits').disabled = byId('discard-edits').disabled = busy || !dirty;
  byId('dirty-count').textContent = dirtyEdits.size;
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

function displayWorkspace(data) {
  workspace = data;
  byId('workspace-path').textContent = data.work_dir;
  byId('layers').replaceChildren(...Object.keys(stages).slice(0, 4).map(key => {
    const layer = data.layers[key];
    const row = node('li');
    const status = node('span', layer.complete ? '已就绪' : layer.exists ? '未完成' : '未生成');
    if (layer.complete) status.dataset.tone = 'good';
    if (layer.exists && !layer.complete) status.dataset.tone = 'warn';
    row.append(node('strong', stages[key]), status);
    return row;
  }));
  const outputs = [...new Set([...data.outputs, ...extraOutputs])];
  byId('outputs').replaceChildren(...outputs.map(path => node('li', path, 'mono')));
  if (!outputs.length) byId('outputs').append(node('li', '暂无导出'));
  engine.setMedia(data.media_url);
  showCurrentCue();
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
    displayWorkspace(data);
    applyPreview(null);
    showView('workspace');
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
  byId('preview-format').value = data ?
    size.width + ' × ' + size.height + ' · ' + data.font.name + ' · ' + data.font.scale.toFixed(2) + '×' : '';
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
    status.textContent = workspace ? '等待 L3 译文' : '';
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
  return node('li', issue.code + (issue.range ? ' · ' + issue.range : ''));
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
  empty.textContent = previewData ? '没有符合当前筛选条件的字幕。' : '打开含 L3 译文的工作区即可校对。';
  updateControls();
}

function subtitleRow(unit) {
  const row = node('li', undefined, 'subtitle-row');
  const issues = issuesById.get(unit.id) ?? [];
  row.classList.toggle('has-issues', issues.length > 0);
  row.classList.toggle('is-active', activeIndices.includes(unit.index));
  row.classList.toggle('is-dirty', dirtyEdits.has(unit.index));
  const time = button(formatTimestamp(unit.start_ms) + ' → ' + formatTimestamp(unit.end_ms),
    () => engine.selectUnit(unit), 'cue-time');
  const editor = node('textarea');
  editor.rows = 2;
  editor.disabled = workspaceBusy;
  editor.setAttribute('aria-label', '第 ' + (unit.index + 1) + ' 条简体中文译文');
  editor.value = dirtyEdits.get(unit.index) ?? unit.text;
  editor.addEventListener('input', () => {
    if (editor.value === unit.text) dirtyEdits.delete(unit.index);
    else dirtyEdits.set(unit.index, editor.value);
    row.classList.toggle('is-dirty', dirtyEdits.has(unit.index));
    updateControls();
  });
  row.append(time, node('p', unit.source_text, 'cue-source'), editor);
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

let cleanPlan = null;
let cleanBusy = false;

function resetClean() {
  cleanPlan = null;
  byId('clean-review').hidden = true;
  byId('clean-check').checked = false;
  byId('confirm-clean').disabled = true;
}

async function cleanAction(handler) {
  if (cleanBusy) return;
  cleanBusy = true;
  for (const id of ['clean-layer', 'clean-preview', 'clean-check', 'cancel-clean', 'confirm-clean']) {
    byId(id).disabled = true;
  }
  try {
    await handler();
  } catch (error) {
    byId('clean-review').hidden = false;
    byId('clean-result').textContent = error.message;
    if (!cleanPlan) {
      byId('clean-paths').replaceChildren();
      byId('clean-check-label').hidden = true;
    }
  } finally {
    cleanBusy = false;
    for (const id of ['clean-layer', 'clean-preview', 'clean-check', 'cancel-clean']) byId(id).disabled = false;
    byId('confirm-clean').disabled = !cleanPlan || !byId('clean-check').checked;
  }
}

async function previewCleanup() {
  resetClean();
  await cleanAction(async () => {
    const layer = byId('clean-layer').value;
    const body = { target_path: workspace.target_path, layer, all: layer === 'all' };
    const result = await api('/api/workspace/clean', {
      method: 'POST', body: { ...body, dry_run: true, confirm: false },
    });
    const paths = result.paths;
    byId('clean-review').hidden = false;
    byId('clean-result').textContent = paths.length ? '以下路径将被删除' : '没有可清理的缓存。';
    byId('clean-paths').replaceChildren(...paths.map(path => node('li', path, 'mono')));
    byId('clean-check-label').hidden = !paths.length;
    if (paths.length) cleanPlan = body;
  });
}

async function confirmCleanup() {
  if (!cleanPlan || !byId('clean-check').checked || cleanPlan.target_path !== workspace.target_path) return;
  await cleanAction(async () => {
    await workspaceAction(async () => {
      stopPreview();
      const result = await api('/api/workspace/clean', {
        method: 'POST', body: { ...cleanPlan, dry_run: false, confirm: true },
      });
      const removedTarget = workspace.target_path === workspace.work_dir && cleanPlan.all;
      const path = removedTarget ?
        workspace.manifest?.input?.path || workspace.target_path.replace(/\.work$/, '') : workspace.target_path;
      byId('clean-dialog').close();
      resetClean();
      notify('已清理 ' + result.paths.length + ' 个缓存路径。');
      try {
        displayWorkspace(await api('/api/workspace', { query: { path } }));
      } catch (error) {
        workspace = null;
        engine.setMedia(null);
        byId('workspace-path').textContent = '请从文件列表重新选择工作区。';
        byId('layers').replaceChildren();
        byId('outputs').replaceChildren(node('li', '暂无导出'));
        showCurrentCue();
        if (!removedTarget || error.status !== 404) notify(error.message, 'bad');
      }
      applyPreview(null);
      await refreshPreview();
      browse();
    });
  });
}

let backend = 'ollama';
let modelRequest;
let doctorRequest;
let ollamaModelEdited = false;
const modelByBackend = { ollama: '', openai: '' };

function endpointOptions() {
  return values(runForm, [backend === 'ollama' ? 'ollama_url' : 'openai_base_url']);
}

async function loadModels() {
  modelRequest?.abort();
  const request = new AbortController();
  modelRequest = request;
  const status = byId('models-status');
  status.textContent = '正在读取模型…';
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
    if (!ollamaModelEdited && !model.value && data.configured_model) model.value = data.configured_model;
    picker.value = data.models.includes(model.value) ? model.value : '';
    status.textContent = (data.reachable ? '推荐 ' : (data.error || 'Ollama 不可达') + ' · 推荐 ') +
      (data.recommended || 'qwen4:35b-a3b');
  } catch (error) {
    if (modelRequest === request && !request.signal.aborted) status.textContent = error.message;
  }
}

const boolLabel = value => value === true ? '是' : value === false ? '否' : '未知';

function credentialSummary(openai) {
  return '密钥已配置 ' + boolLabel(openai?.api_key_configured) +
    ' · SUBJA_OPENAI_API_KEY ' + boolLabel(openai?.SUBJA_OPENAI_API_KEY) +
    ' · OPENAI_API_KEY ' + boolLabel(openai?.OPENAI_API_KEY);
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
    let details = entry.available ? '可用' : entry.error || '不可用';
    if (key === 'ffmpeg' && entry.available) {
      details += ' · 字幕滤镜 ' + boolLabel(entry.subtitles_filter);
      if (entry.filter_error) details += ' · ' + entry.filter_error;
    }
    report.append(node('dt', label), node('dd', details));
  }
  for (const [key, label] of [['ollama', 'Ollama'], ['openai', 'OpenAI 兼容']]) {
    const entry = data[key];
    if (!entry) continue;
    const details = [entry.reachable ? '可达' : '不可达', entry.url, entry.status_code, entry.error, entry.hint];
    if (key === 'openai') details.push(credentialSummary(entry));
    report.append(node('dt', label), node('dd', details.filter(Boolean).join(' · ')));
  }
  if (data.cjk_font?.name) {
    report.append(node('dt', 'CJK 字体'), node('dd', data.cjk_font.name + ' · ' + data.cjk_font.scale + '×'));
  }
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
    status.textContent = error.message;
    credentials.textContent = '无法读取密钥配置状态 · ' + error.message;
  }
}

function switchBackend() {
  const model = runForm.elements.namedItem('model');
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

const jobStates = { queued: '排队中', running: '运行中', completed: '已完成', failed: '失败', cancelled: '已取消' };
const stageOrder = Object.keys(stages);
const jobs = new Map();
const jobRows = new Map();
const jobStreams = new Map();
const cancellingJobs = new Set();
let jobPoll;
let jobsRequest;
let pageActive = true;
const isActive = job => job.status === 'queued' || job.status === 'running';
const jobUrl = job => '/api/jobs/' + encodeURIComponent(job.job_id);

function closeStream(id) {
  jobStreams.get(id)?.close();
  jobStreams.delete(id);
}

function closeStreams() {
  for (const id of jobStreams.keys()) closeStream(id);
}

function syncStreams() {
  if (!pageActive || currentView !== 'jobs') return;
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

function jobRow(job) {
  const row = node('li', undefined, 'job-row');
  const title = node('div', undefined, 'job-title');
  const state = node('span', jobStates[job.status] ?? job.status, 'job-state');
  if (job.status === 'completed') state.dataset.tone = 'good';
  if (job.status === 'failed') state.dataset.tone = 'bad';
  title.append(node('strong', job.target), state);
  row.append(title);
  const meta = node('div', undefined, 'job-meta');
  meta.append(node('span', job.kind === 'burn' ? '压制' : '翻译'));
  if (job.cache_hit) {
    const hit = node('span', '缓存命中');
    hit.dataset.tone = 'good';
    meta.append(hit);
  }
  row.append(meta);
  if (job.stage || job.status === 'running') {
    const section = node('div', undefined, 'job-progress');
    const progress = node('progress');
    const stage = (stages[job.stage] ?? job.stage) || '正在启动';
    progress.setAttribute('aria-label', stage);
    section.append(node('span', stage));
    if (job.total > 0) {
      progress.max = job.total;
      progress.value = job.current;
      section.append(node('span', job.current + ' / ' + job.total, 'mono'));
    }
    section.append(progress);
    row.append(section);
  }
  if (job.message) row.append(node('p', job.message, 'muted job-log'));
  if (job.error) {
    const error = node('p', job.error, 'job-log');
    error.dataset.tone = 'bad';
    row.append(error);
  }
  if (job.result?.burned_video) row.append(node('p', job.result.burned_video, 'muted job-log'));
  const buttons = node('div', undefined, 'actions');
  if (isActive(job)) {
    const pending = cancellingJobs.has(job.job_id);
    const cancel = button(pending ? '已请求取消' : '取消任务', action(() => cancelJob(job)));
    cancel.disabled = pending;
    buttons.append(cancel);
  } else if (job.status === 'completed') {
    buttons.append(button('打开工作区', action(() => openWorkspace(job.result?.work_dir || job.target))));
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
}

function updateJobCount() {
  const list = [...jobs.values()];
  const running = list.filter(job => job.status === 'running').length;
  const queued = list.filter(job => job.status === 'queued').length;
  const badge = byId('job-count');
  badge.textContent = '运行 ' + running + ' · 排队 ' + queued;
  const status = byId('queue-status');
  status.textContent = '队列为空。';
  status.hidden = list.length > 0;
}

async function refreshJobs() {
  if (!pageActive || jobsRequest) return;
  const request = new AbortController();
  jobsRequest = request;
  const previousIds = [...jobs.keys()];
  try {
    const list = await api('/api/jobs', { signal: request.signal });
    if (request.signal.aborted) return;
    const ids = new Set(list.map(job => job.job_id));
    for (const id of previousIds) {
      if (ids.has(id)) continue;
      closeStream(id);
      cancellingJobs.delete(id);
      jobs.delete(id);
      jobRows.get(id)?.remove();
      jobRows.delete(id);
    }
    for (const job of list.reverse()) updateJob(job);
    updateJobCount();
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

async function submitJob(kind, body) {
  const result = await api('/api/jobs/' + kind, { method: 'POST', body });
  updateJob(result);
  showView('jobs');
  syncStreams();
  notify('任务已加入队列。');
}

async function submitRun() {
  const fields = [
    'input_path', 'from_srt', 'language', 'mode', 'backend', 'model', 'batch_size',
    'glossary_path', 'asr_prompt', 'threads', 'out_dir', 'burn', 'force_asr', 'force_translate',
    ...(backend === 'ollama' ? ['unload_after'] : ['reasoning_effort']),
    ...renderFields,
  ];
  const body = { ...values(runForm, fields), ...endpointOptions() };
  if (!body.input_path && !body.from_srt) throw new Error('请选择视频或导入 SRT。');
  const submit = byId('run-submit');
  submit.disabled = true;
  try {
    await submitJob('run', body);
  } finally {
    submit.disabled = false;
  }
}

async function submitBurn() {
  const video = burnVideo();
  if (!video) return;
  const body = { video_path: video, ...values(burnForm, ['crf', 'preset', 'out_path']) };
  await workspaceAction(() => submitJob('burn', body));
}

function startQueue() {
  pageActive = true;
  refreshJobs();
  clearInterval(jobPoll);
  jobPoll = setInterval(refreshJobs, 4000);
}

byId('show-workspace').addEventListener('click', () => showView('workspace'));
byId('show-jobs').addEventListener('click', () => showView('jobs'));
byId('refresh-files').addEventListener('click', () => browse());
byId('refresh-workspace').addEventListener('click', action(() => openWorkspace(workspace.target_path)));
previewForm.addEventListener('submit', event => event.preventDefault());
previewForm.addEventListener('input', () => {
  stopPreview();
  previewTimer = setTimeout(refreshPreview, 250);
});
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
byId('export-subtitles').addEventListener('click', action(exportSubtitles));
byId('open-clean').addEventListener('click', () => {
  resetClean();
  byId('clean-target').textContent = workspace.work_dir;
  byId('clean-layer').value = 'l4';
  byId('clean-dialog').showModal();
});
byId('clean-dialog').addEventListener('cancel', event => {
  if (cleanBusy) event.preventDefault();
});
byId('clean-layer').addEventListener('change', resetClean);
byId('clean-preview').addEventListener('click', action(previewCleanup));
byId('clean-check').addEventListener('change', () => {
  byId('confirm-clean').disabled = !cleanPlan || !byId('clean-check').checked;
});
byId('confirm-clean').addEventListener('click', action(confirmCleanup));
byId('open-doctor').addEventListener('click', () => {
  byId('doctor-dialog').showModal();
  loadDoctor();
});
byId('refresh-doctor').addEventListener('click', loadDoctor);
byId('refresh-models').addEventListener('click', loadModels);
byId('refresh-jobs').addEventListener('click', refreshJobs);
runForm.elements.namedItem('backend').addEventListener('change', switchBackend);
runForm.elements.namedItem('ollama_url').addEventListener('change', loadModels);
runForm.elements.namedItem('openai_base_url').addEventListener('change', loadDoctor);
runForm.elements.namedItem('model').addEventListener('input', event => {
  if (backend !== 'ollama') return;
  ollamaModelEdited = true;
  const picker = byId('ollama-models');
  picker.value = [...picker.options].some(option => option.value === event.target.value) ? event.target.value : '';
});
byId('ollama-models').addEventListener('change', event => {
  ollamaModelEdited = true;
  runForm.elements.namedItem('model').value = event.target.value;
});
runForm.noValidate = true;
burnForm.noValidate = true;
runForm.addEventListener('submit', action(submitRun));
burnForm.addEventListener('submit', action(submitBurn));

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
startQueue();
updateControls();
