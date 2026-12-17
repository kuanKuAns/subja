export function formatTimestamp(ms) {
  const time = Math.max(0, Math.floor(ms));
  const clock = [Math.floor(time / 3600000), Math.floor(time / 60000) % 60, Math.floor(time / 1000) % 60];
  return clock.map(part => String(part).padStart(2, '0')).join(':') +
    '.' + String(time % 1000).padStart(3, '0');
}

export function activeRow(rows, now) {
  let start = 0;
  let end = rows.length;
  while (start < end) {
    const mid = Math.floor((start + end) / 2);
    if (rows[mid].start_ms <= now) start = mid + 1;
    else end = mid;
  }
  const row = rows[start - 1];
  return row && now < row.end_ms ? row : null;
}

export class SubtitlePreviewEngine {
  constructor(stage, video, overlay, onTime) {
    this.stage = stage;
    this.video = video;
    this.overlay = overlay;
    this.onTime = onTime;
    this.preview = null;
    this.mediaUrl = null;
    this.selectedUnit = null;
    this.row = null;
    this.frame = 0;
    this.rowsByIndex = new Map();

    for (const event of ['timeupdate', 'seeked', 'pause', 'ended']) {
      video.addEventListener(event, () => this.update());
    }
    video.addEventListener('play', () => this.update());
    video.addEventListener('loadedmetadata', () => {
      this.resize();
      this.update();
    });
    video.addEventListener('resize', () => this.resize());
    this.observer = new ResizeObserver(() => this.resize());
    this.observer.observe(stage);
  }

  setMedia(url) {
    if (url === this.mediaUrl) return;
    this.mediaUrl = url;
    this.selectedUnit = null;
    this.video.pause();
    this.video.hidden = !url;
    if (url) this.video.src = url;
    else {
      this.video.removeAttribute('src');
      this.video.load();
    }
    this.resize();
    this.update();
  }

  setPreview(preview) {
    this.preview = preview;
    this.row = null;
    this.overlay.replaceChildren();
    this.rowsByIndex.clear();
    if (!preview) this.selectedUnit = null;
    for (const row of preview?.rows ?? []) {
      for (const index of row.source_indices) {
        if (!this.rowsByIndex.has(index)) this.rowsByIndex.set(index, row);
      }
    }
    this.overlay.classList.toggle('cc_box', preview?.style === 'cc_box');
    this.resize();
    this.update();
  }

  selectUnit(unit) {
    if (this.mediaUrl) this.video.currentTime = unit.start_ms / 1000;
    else this.selectedUnit = unit;
    this.update();
  }

  resize() {
    const data = this.preview;
    const resolution = data?.resolution;
    const ratio = resolution ? resolution.width / resolution.height : 16 / 9;
    this.stage.style.setProperty('--stage-ratio', this.mediaUrl ? 16 / 9 : ratio);
    if (!data) return;

    const { clientWidth, clientHeight } = this.stage;
    if (!clientWidth || !clientHeight) return;
    const pictureRatio = this.mediaUrl && this.video.videoHeight ?
      this.video.videoWidth / this.video.videoHeight : ratio;
    const width = Math.min(clientWidth, clientHeight * pictureRatio);
    const height = width / pictureRatio;
    const scale = Math.min(width / resolution.width, height / resolution.height);
    const style = data.font.ass_style;
    const outline = style.outline * scale;
    // ASS size already includes font compensation at the export resolution.
    const size = style.size ?? Math.round(82 * style.resolution_scale * data.font.scale);

    Object.assign(this.overlay.style, {
      width: width + 'px',
      height: height + 'px',
      left: (clientWidth - width) / 2 + 'px',
      top: (clientHeight - height) / 2 + 'px',
      padding: '0 ' + style.margin_r * scale + 'px ' + style.margin_v * scale + 'px ' +
        style.margin_l * scale + 'px',
      fontFamily: JSON.stringify(data.font.name) + ', var(--ui-font)',
      fontSize: size * scale + 'px',
      fontWeight: style.bold ? '700' : '400',
    });
    this.overlay.style.setProperty('--outline', outline + 'px');
    this.overlay.style.setProperty('--diagonal', outline * Math.SQRT1_2 + 'px');
    this.overlay.style.setProperty('--shadow', style.shadow * scale + 'px');
  }

  update() {
    const rows = this.preview?.rows ?? [];
    const staticRow = this.rowsByIndex.get(this.selectedUnit?.index);
    const now = this.mediaUrl ? this.video.currentTime * 1000 : staticRow?.start_ms ?? this.selectedUnit?.start_ms ?? 0;
    const duration = (this.mediaUrl && Number.isFinite(this.video.duration) ? this.video.duration * 1000 : 0) ||
      rows.at(-1)?.end_ms || 0;
    const row = this.mediaUrl ? activeRow(rows, now) : staticRow ?? null;
    if (row !== this.row) {
      this.row = row;
      this.overlay.replaceChildren();
      if (row) {
        const caption = document.createElement('div');
        caption.className = 'subtitle-caption';
        const translation = document.createElement('div');
        translation.textContent = row.lines.join('\n');
        caption.append(translation);
        if (this.preview.srt_format !== 'zh' && row.source_text) {
          const source = document.createElement('div');
          source.className = 'subtitle-source';
          source.textContent = row.source_text;
          caption.append(source);
        }
        this.overlay.append(caption);
      }
    }

    this.onTime(row?.source_indices ?? [], now, duration);
    if (this.mediaUrl && !this.video.paused && !this.video.ended) {
      if (!this.frame) {
        this.frame = requestAnimationFrame(() => {
          this.frame = 0;
          this.update();
        });
      }
    } else if (this.frame) {
      cancelAnimationFrame(this.frame);
      this.frame = 0;
    }
  }
}
