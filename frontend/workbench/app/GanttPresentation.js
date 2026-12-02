import React from './shared/runtime/react.js';
import PlanGanttModel from './PlanGanttModel.js';

const DAY = 86400000, weekdays = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
function axis({ start, end, width, left = 0, viewport = width }) {
  if (start === null) return { bands: [], ticks: [] };
  const span = end > start ? end - start : 1;
  const scale = width / span, low = start + left / scale, high = Math.min(end, start + (left + viewport) / scale);
  const unit = DAY * scale >= 54 ? 'day' : DAY * 30 * scale >= 70 ? 'month' : 'year';
  const date = new Date(low), year = date.getUTCFullYear(), month = date.getUTCMonth();
  let at = Date.UTC(year, unit === 'year' ? 0 : month, unit === 'day' ? date.getUTCDate() : 1);
  const bands = [], crossYear = new Date(start).getUTCFullYear() !== new Date(end).getUTCFullYear();
  while (at < high) {
    const d = new Date(at), wire = d.toISOString(), y = d.getUTCFullYear(), m = d.getUTCMonth();
    const next = unit === 'day' ? at + DAY : unit === 'month' ? Date.UTC(y, m + 1, 1) : Date.UTC(y + 1, 0, 1);
    const label = unit === 'day' ? wire.slice(crossYear ? 0 : 5, 10) + ' ' + weekdays[d.getUTCDay()] : unit === 'month' ? y + '年' + (m + 1) + '月' : y + '年';
    const begin = Math.max(start, low, at), finish = Math.min(end, high, next);
    bands.push({ at, x: (begin - start) * scale, width: (finish - begin) * scale, label });
    at = next;
  }
  const ticks = PlanGanttModel.ticks(start, end, width, left, viewport);
  const step = PlanGanttModel.tickStep(start, end, width);
  if (left === 0 && (!ticks.length || ticks[0].x > 75)) ticks.unshift({ at: start, x: 0, label: PlanGanttModel.wire(start) });
  return { bands, ticks: ticks.map(tick => ({ ...tick, label: step >= DAY * 28 ? tick.label.slice(0, 7) : step >= DAY ? tick.label.slice(5, 10) : step < 60000 ? tick.label.slice(11, 19) : tick.label.slice(11, 16) })) };
}
// 条内资源文字取泳道之外的维度：设备视图写人员，人员视图写设备，批次视图写设备 / 人员。label(kind) 给出该维资源名。
const laneResourceKinds = { machine: ['operator'], operator: ['machine'], batch: ['machine', 'operator'] };
function laneResource(mode, label) { return laneResourceKinds[mode].map(label).join(' / '); }
// 条内第二行：批次视图的泳道已是批次，写资源和分件；设备或人员视图写批次、另一维资源和分件。
function taskLines({ sequence, process, batch, piece, resource }, mode, width) {
  if (width < 28) return { primary: '', secondary: '' };
  return { primary: width < 75 ? process : [sequence, process].filter(value => value !== null && value !== undefined && value !== '').join(' '),
    secondary: width < 75 ? '' : (mode === 'batch' ? [resource, piece] : [batch, resource, piece]).filter(Boolean).join(' · ') };
}
function palette(node) {
  const style = getComputedStyle(node), value = key => style.getPropertyValue(key).trim(), colors = {};
  for (const tone of ['primary', 'critical', 'success', 'plan', 'overlap']) colors[tone] = {
    fill: value('--wb-gantt-' + tone + '-fill'), edge: value('--wb-gantt-' + tone + '-edge'), ink: value('--wb-gantt-' + tone + '-ink') };
  return { ...colors, gold: value('--wb-gantt-gold'), text: value('--ui-text'), font: value('--wb-gantt-font') };
}
function useCanvasPaint(ref, paint, colors, deps, printing = false) {
  const current = React.useRef(paint), printState = React.useRef(printing), request = React.useRef(null); current.current = paint; printState.current = printing;
  React.useLayoutEffect(() => {
    let frame = null, live = true;
    function draw() {
      if (frame !== null) cancelAnimationFrame(frame); frame = null;
      const node = ref.current; if (!live || !node) return;
      // Layout dimensions remain in the same CSS coordinates as the marks when paginated print scales the visual rectangle.
      const width = node.clientWidth, height = node.clientHeight, dpr = window.devicePixelRatio || 1;
      const bufferWidth = Math.max(1, Math.round(width * dpr)), bufferHeight = Math.max(1, Math.round(height * dpr));
      if (node.width !== bufferWidth) node.width = bufferWidth;
      if (node.height !== bufferHeight) node.height = bufferHeight;
      const ctx = node.getContext('2d'); ctx.setTransform(dpr, 0, 0, dpr, 0, 0); ctx.clearRect(0, 0, width, height);
      current.current(ctx, width, height, colors(node));
    }
    function schedule() {
      if (!live) return;
      if (printState.current) { draw(); return; }
      if (frame !== null) return;
      frame = -1;
      const id = requestAnimationFrame(draw); if (frame === -1) frame = id;
    }
    request.current = schedule;
    const theme = new MutationObserver(schedule), resize = new ResizeObserver(schedule);
    theme.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class'] }); resize.observe(ref.current);
    const media = window.matchMedia('print');
    media.addEventListener('change', schedule);
    window.addEventListener('beforeprint', draw); window.addEventListener('afterprint', schedule); window.addEventListener('resize', schedule);
    return () => {
      live = false; request.current = null; if (frame !== null) cancelAnimationFrame(frame);
      theme.disconnect(); resize.disconnect(); window.removeEventListener('beforeprint', draw); window.removeEventListener('afterprint', schedule); window.removeEventListener('resize', schedule);
      media.removeEventListener('change', schedule);
    };
  }, []);
  React.useLayoutEffect(() => { if (request.current) request.current(); }, [printing, ...deps]);
}
function rounded(ctx, x, y, width, height) {
  const radius = Math.min(4, width / 2, height / 2);
  ctx.beginPath(); ctx.moveTo(x + radius, y); ctx.lineTo(x + width - radius, y); ctx.quadraticCurveTo(x + width, y, x + width, y + radius);
  ctx.lineTo(x + width, y + height - radius); ctx.quadraticCurveTo(x + width, y + height, x + width - radius, y + height);
  ctx.lineTo(x + radius, y + height); ctx.quadraticCurveTo(x, y + height, x, y + height - radius);
  ctx.lineTo(x, y + radius); ctx.quadraticCurveTo(x, y, x + radius, y); ctx.closePath();
}
function fitText(ctx, text, width) {
  if (ctx.measureText(text).width <= width) return text;
  if (ctx.measureText('…').width > width) return '';
  let low = 0, high = text.length;
  while (low < high) { const mid = Math.ceil((low + high) / 2); if (ctx.measureText(text.slice(0, mid) + '…').width <= width) low = mid; else high = mid - 1; }
  return text.slice(0, low) + '…';
}
const PRINT_WIDTH = 640, PRINT_TIER_HEIGHT = 14, PRINT_OVERFLOW_BAND_TIERS = 8, PRINT_LABEL_MAX_SHIFT = 48;
// A4 纵向 210mm 扣左右各 12mm 页边距（186mm ≈ 703px）及 .plan-board-frame 左右 2px 边框后实测内容宽 701px，取 700 留足像素舍入余量。
const PRINT_A4_PORTRAIT_CONTENT_WIDTH = 700;
function printContinuationLabel(row) {
  return row.before ? row.label + ' · 原安排（续图号）' : row.label + '（续图号）';
}
function continuationCharWidth(ch) {
  if (ch.codePointAt(0) > 0x7f) return 9.6;
  if (/[ilI1.,:;'"|/]/.test(ch)) return 4.5;
  if (/[MW]/.test(ch)) return 8.8;
  if (/[A-Z]/.test(ch)) return 7.4;
  return 6.2;
}
function estimateContinuationLines(text, labelWidth) {
  const lineBudget = labelWidth - 36;
  let lines = 1, lineWidth = 0;
  for (const token of text.match(/[\x21-\x7e]+|\s+|[^\x00-\x7f]/g)) {
    if (token.charCodeAt(0) <= 0x20) {
      if (lineWidth > 0) lineWidth += 4.5;
      continue;
    }
    let tokenWidth = 0;
    for (const ch of token) tokenWidth += continuationCharWidth(ch);
    if (lineWidth > 0 && lineWidth + tokenWidth > lineBudget) {
      lines++;
      lineWidth = 0;
    }
    if (tokenWidth <= lineBudget) {
      lineWidth += tokenWidth;
    } else {
      for (const ch of token) {
        const charWidth = continuationCharWidth(ch);
        if (lineWidth > 0 && lineWidth + charWidth > lineBudget) {
          lines++;
          lineWidth = charWidth;
        } else {
          lineWidth += charWidth;
        }
      }
    }
  }
  return lines;
}
function overflowBandMinHeight(label, labelWidth, width) {
  const lines = estimateContinuationLines(label, labelWidth);
  const cssHeight = lines * 12 + 6;
  const minScale = (PRINT_A4_PORTRAIT_CONTENT_WIDTH - labelWidth) / width;
  return Math.ceil(cssHeight / minScale);
}
function printLabelPlacer(viewport, baseTiers) {
  const occupied = Array.from({ length: baseTiers }, () => []), gap = 2;
  const ensure = tier => { while (occupied.length <= tier) occupied.push([]); };
  const collides = (tier, start, end) => occupied[tier].some(iv => start < iv.end + gap && end + gap > iv.start);
  const reserve = (start, end, tier) => { ensure(tier); occupied[tier].push({ start, end }); };
  function scanTier(tier, anchorX, labelWidth, maxStart) {
    const list = occupied[tier];
    const minX = Math.max(0, anchorX - PRINT_LABEL_MAX_SHIFT), maxX = Math.min(maxStart, anchorX + PRINT_LABEL_MAX_SHIFT);
    let best = null;
    const consider = x => {
      if (x < minX || x > maxX) return;
      const dist = Math.abs(x - anchorX);
      if (!best || dist < best.dist) best = { x, tier, dist };
    };
    if (!collides(tier, anchorX, anchorX + labelWidth)) return { x: anchorX, tier, dist: 0 };
    let rx = anchorX;
    while (rx <= maxX) {
      const hit = list.find(iv => rx < iv.end + gap && rx + labelWidth + gap > iv.start);
      if (!hit) { consider(rx); break; }
      rx = hit.end + gap;
    }
    let lx = anchorX;
    while (lx >= minX) {
      const hit = list.find(iv => lx < iv.end + gap && lx + labelWidth + gap > iv.start);
      if (!hit) { consider(lx); break; }
      lx = hit.start - gap - labelWidth;
    }
    return best;
  }
  function place(barLeft, barRight, labelWidth) {
    const maxStart = Math.max(0, viewport - labelWidth);
    const rightX = barRight + 3, leftX = barLeft - 3 - labelWidth;
    const preferRight = rightX + labelWidth <= viewport - 2;
    const prefX = Math.max(0, Math.min(maxStart, preferRight ? rightX : leftX));
    const altX = preferRight ? (leftX >= 0 ? leftX : null) : (rightX + labelWidth <= viewport ? rightX : null);
    for (let tier = 0; tier < baseTiers; tier++) {
      if (!collides(tier, prefX, prefX + labelWidth)) {
        reserve(prefX, prefX + labelWidth, tier);
        return { x: prefX, tier, left: prefX + labelWidth <= barLeft + 1 };
      }
    }
    let best = null;
    for (let tier = 0; tier < baseTiers; tier++) {
      if (altX !== null && Math.abs(altX - prefX) <= PRINT_LABEL_MAX_SHIFT && !collides(tier, altX, altX + labelWidth)) {
        const dist = Math.abs(altX - prefX);
        if (!best || dist < best.dist) best = { x: altX, tier, dist };
      }
      const cand = scanTier(tier, prefX, labelWidth, maxStart);
      if (cand && (!best || cand.dist < best.dist)) best = cand;
    }
    if (best) {
      reserve(best.x, best.x + labelWidth, best.tier);
      return { x: best.x, tier: best.tier, left: best.x + labelWidth <= barLeft + 1 };
    }
    for (let tier = baseTiers; tier < occupied.length; tier++) {
      const cand = scanTier(tier, prefX, labelWidth, maxStart);
      if (cand) {
        reserve(cand.x, cand.x + labelWidth, tier);
        return { x: cand.x, tier, left: cand.x + labelWidth <= barLeft + 1 };
      }
    }
    const nextTier = occupied.length;
    reserve(prefX, prefX + labelWidth, nextTier);
    return { x: prefX, tier: nextTier, left: prefX + labelWidth <= barLeft + 1 };
  }
  return { reserve, place, tierCount: () => occupied.length };
}
function printBaseTierY(tier, before) {
  if (before) return tier === 0 ? 0 : 13;
  return tier === 0 ? 20 : tier === 1 ? 5 : 36;
}
// 打印态统一使用 [0, 640] 逻辑坐标系：先在条身/点菱形跨越的全部基础层登记矩形占用，
// 再为外置图号在可读窗口内寻找无碰撞空位；基础层满槽时自动在条身下方开辟溢出层并按固定层数切分为分页短块。
function layoutPrintLane(row, items, model, width, labelOf, labelWidth) {
  const baseHeight = row.before ? 26 : 56, baseTiers = row.before ? 2 : 3;
  const span = model.end > model.start ? model.end - model.start : 1, scale = width / span;
  const placer = printLabelPlacer(width, baseTiers);
  const marks = [], external = [];
  for (const item of items) {
    const text = String(labelOf(item));
    const badgeWidth = Math.max(12, text.length * 8 + 4);
    const rawX = (item.start - model.start) * scale;
    if (row.point) {
      const cy = row.before ? 13 : 27;
      const left = Math.max(0, rawX - 7), right = Math.min(width, rawX + 7);
      if (row.before) { placer.reserve(left, right, 0); placer.reserve(left, right, 1); }
      else placer.reserve(left, right, 0);
      marks.push({ item, point: true, cx: rawX, cy });
      external.push({ item, text, badgeWidth, left, right });
      continue;
    }
    const rawW = (item.end - item.start) * scale;
    const w = Math.min(width, Math.max(1, rawW));
    const x = Math.max(0, Math.min(rawX, width - w));
    const y = row.before ? 4 : 7, h = row.before ? 18 : 40;
    for (let t = 0; t < baseTiers; t++) placer.reserve(x, x + w, t);
    const inlineRoom = Math.max(20, badgeWidth + 8);
    const inline = w >= inlineRoom ? { x: x + 4, textY: y + h / 2 + 3.5, text } : null;
    marks.push({ item, point: false, x, y, w, h, inline });
    if (!inline) external.push({ item, text, badgeWidth, left: x, right: x + w });
  }
  const baseLabels = [], buckets = [];
  for (const { item, text, badgeWidth, left, right } of external) {
    const placed = placer.place(left, right, badgeWidth);
    if (placed.tier < baseTiers) {
      const y = printBaseTierY(placed.tier, row.before);
      const boxHeight = row.before ? 12 : 13;
      baseLabels.push({ x: placed.x, y, height: boxHeight, textY: y + boxHeight - 2.5, tier: placed.tier, labelWidth: badgeWidth, left: placed.left, text, item });
    } else {
      const overflowOffset = placed.tier - baseTiers;
      const bandIndex = Math.floor(overflowOffset / PRINT_OVERFLOW_BAND_TIERS);
      const localTier = overflowOffset % PRINT_OVERFLOW_BAND_TIERS;
      const y = 2 + localTier * PRINT_TIER_HEIGHT;
      while (buckets.length <= bandIndex) buckets.push([]);
      buckets[bandIndex].push({ x: placed.x, y, height: 13, textY: y + 10.5, tier: placed.tier, labelWidth: badgeWidth, left: placed.left, text, item });
    }
  }
  const overflowTiers = placer.tierCount() - baseTiers;
  const overflowBands = [];
  const continuationLabel = overflowTiers > 0 ? printContinuationLabel(row) : '';
  let bandY = baseHeight;
  if (overflowTiers > 0) {
    const minBandHeight = overflowBandMinHeight(continuationLabel, labelWidth, width);
    for (let bandIndex = 0; bandIndex < buckets.length; bandIndex++) {
      const count = Math.min(PRINT_OVERFLOW_BAND_TIERS, overflowTiers - bandIndex * PRINT_OVERFLOW_BAND_TIERS);
      const bandHeight = Math.max(minBandHeight, count * PRINT_TIER_HEIGHT + 4);
      overflowBands.push({ index: bandIndex, y: bandY, height: bandHeight, labels: buckets[bandIndex] });
      bandY += bandHeight;
    }
  }
  return { baseHeight, height: bandY, continuationLabel, marks, baseLabels, overflowBands };
}
function paintBar(ctx, { x, y, width, height, fill, edge, lineWidth = 1, dashed = false, texture = null, textureColor = edge, textColor, font, lines, viewport, onTime = false, locked = false, statusColor, critical = false, criticalColor = edge, muted = false }) {
  if (width <= 0) return;
  ctx.save(); if (muted) ctx.globalAlpha = .66; rounded(ctx, x, y, width, height); ctx.fillStyle = fill; ctx.fill();
  if (texture) {
    ctx.save(); ctx.clip(); ctx.strokeStyle = textureColor; ctx.lineWidth = 1; ctx.globalAlpha = .25;
    const spacing = texture === 'external' ? 10 : 6;
    for (let stripe = Math.floor((Math.max(0, -x) - height) / spacing) * spacing; stripe < Math.min(width, viewport - x); stripe += spacing) {
      ctx.beginPath(); ctx.moveTo(x + stripe, texture === 'external' ? y : y + height); ctx.lineTo(x + stripe + height, texture === 'external' ? y + height : y); ctx.stroke();
    }
    ctx.restore();
  }
  ctx.strokeStyle = edge; ctx.lineWidth = Math.min(lineWidth, width); ctx.setLineDash(dashed ? [4, 3] : []);
  rounded(ctx, x + ctx.lineWidth / 2, y + ctx.lineWidth / 2, width - ctx.lineWidth, height - ctx.lineWidth); ctx.stroke();
  if (critical) {
    ctx.save(); rounded(ctx, x, y, width, height); ctx.clip(); ctx.fillStyle = criticalColor; ctx.fillRect(x, y, width, 3); ctx.restore();
  }
  if (lines && lines.primary) {
    const textX = Math.max(0, x) + 4, room = Math.min(viewport, x + width) - textX - 4;
    ctx.font = font; ctx.fillStyle = textColor;
    ctx.fillText(fitText(ctx, lines.primary, room), textX, y + (lines.secondary ? 16 : height / 2 + 4));
    if (lines.secondary) ctx.fillText(fitText(ctx, lines.secondary, room), textX, y + 31);
  }
  if (width >= 28 && (onTime || locked)) {
    ctx.fillStyle = statusColor;
    if (locked) ctx.fillRect(x + width - 8, y + 3, 4, 4);
    if (onTime) { ctx.beginPath(); ctx.arc(x + width - 6, y + height - 5, 2, 0, Math.PI * 2); ctx.fill(); }
  }
  ctx.restore();
}
// 正时长条在时间轴像素坐标 [0, width] 下的统一几何（DOM/画布绘制、视口裁剪、连线可见与鼠标命中共用）：
// 亚像素正时长条保底 1px 可见，withInset 为正式甘特条启用两端留隙。
function barGeometry(itemStart, itemEnd, modelStart, scale, withInset = false) {
  const rawX = (itemStart - modelStart) * scale;
  const rawWidth = (itemEnd - itemStart) * scale;
  if (!withInset) return { x: rawX, width: Math.max(1, rawWidth), rawX, rawWidth };
  const inset = rawWidth < 2 ? 0 : Math.min(2, rawWidth * 0.1);
  const width = rawWidth < 2 ? Math.max(1, rawWidth) : Math.max(1, rawWidth - inset * 2);
  return { x: rawX + inset, width, rawX, rawWidth };
}
function isBarPaintedInViewport(itemStart, itemEnd, leftPx, rightPx, modelStart, scale, withInset = false) {
  if (rightPx <= leftPx) return false;
  const geom = barGeometry(itemStart, itemEnd, modelStart, scale, withInset);
  return geom.x + geom.width > leftPx && geom.x < rightPx;
}
function visiblePaintedItems(items, leftPx, rightPx, modelStart, scale, withInset = false) {
  if (rightPx <= leftPx || !items.length) return [];
  const low = PlanGanttModel.firstIntersecting(items, modelStart + (leftPx - 1) / scale);
  const result = [];
  for (let index = low; index < items.length; index++) {
    const item = items[index];
    const geom = barGeometry(item.start, item.end, modelStart, scale, withInset);
    if (geom.rawX >= rightPx) break;
    if (geom.x + geom.width > leftPx && geom.x < rightPx) result.push(item);
  }
  return result;
}
// 按与绘制完全一致的像素区间命中已按时间排序的非重叠正时长条：
// 绘制右端相对真实结束最多向右延伸 1px，二分定位首个 item.end > modelStart + (pointerX - 1) / scale 后扫描至 rawX > pointerX。
function hitPaintedBar(items, pointerX, modelStart, scale, withInset = false) {
  const low = PlanGanttModel.firstIntersecting(items, modelStart + (pointerX - 1) / scale);
  let matched;
  for (let index = low; index < items.length; index++) {
    const item = items[index];
    const geom = barGeometry(item.start, item.end, modelStart, scale, withInset);
    if (geom.rawX > pointerX) break;
    if (pointerX >= geom.x && pointerX < geom.x + geom.width) matched = item;
  }
  return matched;
}
const GanttPresentation = { PRINT_WIDTH, axis, laneResource, taskLines, palette, layoutPrintLane, paintBar, barGeometry, isBarPaintedInViewport, visiblePaintedItems, hitPaintedBar, useCanvasPaint };
export { GanttPresentation, PRINT_WIDTH, axis, laneResource, taskLines, palette, layoutPrintLane, paintBar, barGeometry, isBarPaintedInViewport, visiblePaintedItems, hitPaintedBar, useCanvasPaint };
export default GanttPresentation;
