import PlanGanttModel from './PlanGanttModel.js';
import SegmentLaneModel from './SegmentLaneModel.js';
import React from './shared/runtime/react.js';
import WorkbenchFormat from './WorkbenchFormat.js';

const DAY = 86400000,
  weekdays = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
function axis({ start, end, width, left = 0, viewport = width }) {
  if (start === null) return { bands: [], ticks: [] };
  const span = end > start ? end - start : 1;
  const scale = width / span,
    low = start + left / scale,
    high = Math.min(end, start + (left + viewport) / scale);
  const unit = DAY * scale >= 54 ? 'day' : DAY * 30 * scale >= 70 ? 'month' : 'year';
  const date = new Date(low),
    year = date.getUTCFullYear(),
    month = date.getUTCMonth();
  let at = Date.UTC(year, unit === 'year' ? 0 : month, unit === 'day' ? date.getUTCDate() : 1);
  const bands = [],
    crossYear = new Date(start).getUTCFullYear() !== new Date(end).getUTCFullYear();
  while (at < high) {
    const d = new Date(at),
      wire = d.toISOString(),
      y = d.getUTCFullYear(),
      m = d.getUTCMonth();
    const next = unit === 'day' ? at + DAY : unit === 'month' ? Date.UTC(y, m + 1, 1) : Date.UTC(y + 1, 0, 1);
    const label =
      unit === 'day'
        ? wire.slice(crossYear ? 0 : 5, 10) + ' ' + weekdays[d.getUTCDay()]
        : unit === 'month'
          ? y + '年' + (m + 1) + '月'
          : y + '年';
    const begin = Math.max(start, low, at),
      finish = Math.min(end, high, next);
    // 两端的日期可能只露出一小部分。缩短文字，不改变日期分界或刻度坐标。
    const space = (finish - begin) * scale;
    let text = label;
    if (unit === 'day' && space < (crossYear ? 122 : 86)) {
      text =
        crossYear && space >= 86
          ? wire.slice(0, 10)
          : space >= 46
            ? wire.slice(5, 10)
            : space >= 36
              ? d.getUTCDate() + '日'
              : '';
    } else if (unit === 'month' && space < 80) {
      text = space >= 62 ? wire.slice(0, 7) : space >= 36 ? m + 1 + '月' : '';
    } else if (unit === 'year' && space < 54) text = space >= 40 ? String(y) : '';
    bands.push({ at, x: (begin - start) * scale, width: space, label: text, title: label });
    at = next;
  }
  const ticks = PlanGanttModel.ticks(start, end, width, left, viewport);
  const step = PlanGanttModel.tickStep(start, end, width);
  if (left === 0 && (!ticks.length || ticks[0].x > 75))
    ticks.unshift({ at: start, x: 0, label: PlanGanttModel.wire(start) });
  return {
    bands,
    ticks: ticks.map((tick) => {
      const label =
        unit === 'year'
          ? tick.label.slice(0, 7)
          : unit === 'month'
            ? tick.label.slice(5, 10)
            : tick.label.slice(11, step < 60000 ? 19 : 16);
      // 保留边缘网格线，只有能完整放下的刻度才印文字。
      const showLabel = tick.x >= left && tick.x + label.length * 8 + 12 <= Math.min(width, left + viewport);
      return { ...tick, label, showLabel };
    }),
  };
}
// 条内资源文字取泳道之外的维度：设备视图写人员，人员视图写设备，批次视图写设备 / 人员。label(kind) 给出该维资源名。
const laneResourceKinds = { machine: ['operator'], operator: ['machine'], batch: ['machine', 'operator'] };
function laneResource(mode, label) {
  return laneResourceKinds[mode].map(label).join(' / ');
}
// 条内第二行：批次视图的泳道已是批次，写资源和分件；设备或人员视图写批次、另一维资源和分件。
function taskLines({ sequence, process, batch, piece, resource }, mode, width) {
  if (width < 28) return { primary: '', secondary: '' };
  return {
    primary:
      width < 75
        ? process
        : [sequence, process].filter((value) => value !== null && value !== undefined && value !== '').join(' '),
    secondary:
      width < 75 ? '' : (mode === 'batch' ? [resource, piece] : [batch, resource, piece]).filter(Boolean).join(' · '),
  };
}
// 键盘焦点独立于当前选中和关键链，外框不覆盖任务本身的颜色与线型。
function paintFocus(ctx, color, x, y, width, height) {
  ctx.save();
  ctx.setLineDash([]);
  ctx.strokeStyle = color;
  ctx.lineWidth = 2;
  ctx.strokeRect(x - 2, y - 2, width + 4, height + 4);
  ctx.restore();
}
function palette(node) {
  const style = getComputedStyle(node),
    value = (key) => style.getPropertyValue(key).trim(),
    colors = {};
  for (const tone of ['primary', 'critical', 'success', 'plan', 'overlap'])
    colors[tone] = {
      fill: value('--wb-gantt-' + tone + '-fill'),
      edge: value('--wb-gantt-' + tone + '-edge'),
      ink: value('--wb-gantt-' + tone + '-ink'),
    };
  return {
    ...colors,
    selected: value('--ui-choice-icon'),
    text: value('--ui-text'),
    font: value('--wb-gantt-font'),
  };
}
function useCanvasPaint(ref, paint, colors, deps, printing = false) {
  const current = React.useRef(paint),
    printState = React.useRef(printing),
    request = React.useRef(null);
  current.current = paint;
  printState.current = printing;
  React.useLayoutEffect(() => {
    let frame = null,
      live = true;
    function draw() {
      if (frame !== null) cancelAnimationFrame(frame);
      frame = null;
      const node = ref.current;
      if (!live || !node) return;
      // Layout dimensions remain in the same CSS coordinates as the marks when paginated print scales the visual rectangle.
      const width = node.clientWidth,
        height = node.clientHeight,
        dpr = window.devicePixelRatio || 1;
      const bufferWidth = Math.max(1, Math.round(width * dpr)),
        bufferHeight = Math.max(1, Math.round(height * dpr));
      if (node.width !== bufferWidth) node.width = bufferWidth;
      if (node.height !== bufferHeight) node.height = bufferHeight;
      const ctx = node.getContext('2d');
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, width, height);
      current.current(ctx, width, height, colors(node));
    }
    function schedule() {
      if (!live) return;
      if (printState.current) {
        draw();
        return;
      }
      if (frame !== null) return;
      frame = -1;
      const id = requestAnimationFrame(draw);
      if (frame === -1) frame = id;
    }
    request.current = schedule;
    const theme = new MutationObserver(schedule),
      resize = new ResizeObserver(schedule);
    theme.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme', 'class'] });
    resize.observe(ref.current);
    const media = window.matchMedia('print');
    media.addEventListener('change', schedule);
    window.addEventListener('beforeprint', draw);
    window.addEventListener('afterprint', schedule);
    window.addEventListener('resize', schedule);
    return () => {
      live = false;
      request.current = null;
      if (frame !== null) cancelAnimationFrame(frame);
      theme.disconnect();
      resize.disconnect();
      window.removeEventListener('beforeprint', draw);
      window.removeEventListener('afterprint', schedule);
      window.removeEventListener('resize', schedule);
      media.removeEventListener('change', schedule);
    };
  }, []);
  React.useLayoutEffect(() => {
    if (request.current) request.current();
  }, [printing, ...deps]);
}
function rounded(ctx, x, y, width, height) {
  const radius = Math.min(4, width / 2, height / 2);
  ctx.beginPath();
  ctx.moveTo(x + radius, y);
  ctx.lineTo(x + width - radius, y);
  ctx.quadraticCurveTo(x + width, y, x + width, y + radius);
  ctx.lineTo(x + width, y + height - radius);
  ctx.quadraticCurveTo(x + width, y + height, x + width - radius, y + height);
  ctx.lineTo(x + radius, y + height);
  ctx.quadraticCurveTo(x, y + height, x, y + height - radius);
  ctx.lineTo(x, y + radius);
  ctx.quadraticCurveTo(x, y, x + radius, y);
  ctx.closePath();
}
function fitText(ctx, text, width) {
  if (ctx.measureText(text).width <= width) return text;
  if (ctx.measureText('…').width > width) return '';
  let low = 0,
    high = text.length;
  while (low < high) {
    const mid = Math.ceil((low + high) / 2);
    if (ctx.measureText(text.slice(0, mid) + '…').width <= width) low = mid;
    else high = mid - 1;
  }
  return text.slice(0, low) + '…';
}
const PRINT_WIDTH = 640,
  PRINT_TIER_HEIGHT = 14,
  PRINT_OVERFLOW_BAND_TIERS = 8,
  PRINT_LABEL_MAX_SHIFT = 48;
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
  let lines = 1,
    lineWidth = 0;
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
  const occupied = Array.from({ length: baseTiers }, () => []),
    gap = 2;
  const ensure = (tier) => {
    while (occupied.length <= tier) occupied.push([]);
  };
  const collides = (tier, start, end) => occupied[tier].some((iv) => start < iv.end + gap && end + gap > iv.start);
  const reserve = (start, end, tier) => {
    ensure(tier);
    occupied[tier].push({ start, end });
  };
  function scanTier(tier, anchorX, labelWidth, maxStart) {
    const list = occupied[tier];
    const minX = Math.max(0, anchorX - PRINT_LABEL_MAX_SHIFT),
      maxX = Math.min(maxStart, anchorX + PRINT_LABEL_MAX_SHIFT);
    let best = null;
    const consider = (x) => {
      if (x < minX || x > maxX) return;
      const dist = Math.abs(x - anchorX);
      if (!best || dist < best.dist) best = { x, tier, dist };
    };
    if (!collides(tier, anchorX, anchorX + labelWidth)) return { x: anchorX, tier, dist: 0 };
    let rx = anchorX;
    while (rx <= maxX) {
      const hit = list.find((iv) => rx < iv.end + gap && rx + labelWidth + gap > iv.start);
      if (!hit) {
        consider(rx);
        break;
      }
      rx = hit.end + gap;
    }
    let lx = anchorX;
    while (lx >= minX) {
      const hit = list.find((iv) => lx < iv.end + gap && lx + labelWidth + gap > iv.start);
      if (!hit) {
        consider(lx);
        break;
      }
      lx = hit.start - gap - labelWidth;
    }
    return best;
  }
  function place(barLeft, barRight, labelWidth) {
    const maxStart = Math.max(0, viewport - labelWidth);
    const rightX = barRight + 3,
      leftX = barLeft - 3 - labelWidth;
    const preferRight = rightX + labelWidth <= viewport - 2;
    const prefX = Math.max(0, Math.min(maxStart, preferRight ? rightX : leftX));
    const altX = preferRight ? (leftX >= 0 ? leftX : null) : rightX + labelWidth <= viewport ? rightX : null;
    for (let tier = 0; tier < baseTiers; tier++) {
      if (!collides(tier, prefX, prefX + labelWidth)) {
        reserve(prefX, prefX + labelWidth, tier);
        return { x: prefX, tier, left: prefX + labelWidth <= barLeft + 1 };
      }
    }
    let best = null;
    for (let tier = 0; tier < baseTiers; tier++) {
      if (
        altX !== null &&
        Math.abs(altX - prefX) <= PRINT_LABEL_MAX_SHIFT &&
        !collides(tier, altX, altX + labelWidth)
      ) {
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
  const baseHeight = row.before ? 26 : 56,
    baseTiers = row.before ? 2 : 3;
  const span = model.end > model.start ? model.end - model.start : 1,
    scale = width / span;
  const placer = printLabelPlacer(width, baseTiers);
  const marks = [],
    external = [];
  for (const item of items) {
    const text = String(labelOf(item));
    const badgeWidth = Math.max(12, text.length * 8 + 4);
    const rawX = (item.start - model.start) * scale;
    if (row.point) {
      const cy = row.before ? 13 : 27;
      const left = Math.max(0, rawX - 7),
        right = Math.min(width, rawX + 7);
      if (row.before) {
        placer.reserve(left, right, 0);
        placer.reserve(left, right, 1);
      } else placer.reserve(left, right, 0);
      marks.push({ item, point: true, cx: rawX, cy });
      external.push({ item, text, badgeWidth, left, right });
      continue;
    }
    // 条起止已由 SegmentLaneModel.bars 裁入轴域，亚像素条保底 1px；贴着右缘不足 1px 时左移到 width - 1 不越界。
    const w = Math.max(1, (item.end - item.start) * scale),
      x = Math.min(rawX, width - w);
    const y = row.before ? 4 : 7,
      h = row.before ? 18 : 40;
    for (let t = 0; t < baseTiers; t++) placer.reserve(x, x + w, t);
    const inlineRoom = Math.max(20, badgeWidth + 8);
    const inline = w >= inlineRoom ? { x: x + 4, textY: y + h / 2 + 3.5, text } : null;
    marks.push({ item, point: false, x, y, w, h, inline });
    if (!inline) external.push({ item, text, badgeWidth, left: x, right: x + w });
  }
  const baseLabels = [],
    buckets = [];
  for (const { item, text, badgeWidth, left, right } of external) {
    const placed = placer.place(left, right, badgeWidth);
    if (placed.tier < baseTiers) {
      const y = printBaseTierY(placed.tier, row.before);
      const boxHeight = row.before ? 12 : 13;
      baseLabels.push({
        x: placed.x,
        y,
        height: boxHeight,
        textY: y + boxHeight - 2.5,
        tier: placed.tier,
        labelWidth: badgeWidth,
        left: placed.left,
        text,
        item,
      });
    } else {
      const overflowOffset = placed.tier - baseTiers;
      const bandIndex = Math.floor(overflowOffset / PRINT_OVERFLOW_BAND_TIERS);
      const localTier = overflowOffset % PRINT_OVERFLOW_BAND_TIERS;
      const y = 2 + localTier * PRINT_TIER_HEIGHT;
      while (buckets.length <= bandIndex) buckets.push([]);
      buckets[bandIndex].push({
        x: placed.x,
        y,
        height: 13,
        textY: y + 10.5,
        tier: placed.tier,
        labelWidth: badgeWidth,
        left: placed.left,
        text,
        item,
      });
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
function paintBar(
  ctx,
  {
    x,
    y,
    width,
    height,
    fill,
    edge,
    lineWidth = 1,
    dashed = false,
    texture = null,
    textureColor = edge,
    textColor,
    font,
    lines,
    viewport,
    onTime = false,
    retained = false,
    statusColor,
    muted = false,
  },
) {
  if (width <= 0) return;
  ctx.save();
  if (muted) ctx.globalAlpha = 0.66;
  rounded(ctx, x, y, width, height);
  ctx.fillStyle = fill;
  ctx.fill();
  if (texture) {
    ctx.save();
    ctx.clip();
    ctx.strokeStyle = textureColor;
    ctx.lineWidth = 1;
    ctx.globalAlpha = 0.25;
    const spacing = texture === 'external' ? 10 : 6;
    for (
      let stripe = Math.floor((Math.max(0, -x) - height) / spacing) * spacing;
      stripe < Math.min(width, viewport - x);
      stripe += spacing
    ) {
      ctx.beginPath();
      ctx.moveTo(x + stripe, texture === 'external' ? y : y + height);
      ctx.lineTo(x + stripe + height, texture === 'external' ? y + height : y);
      ctx.stroke();
    }
    ctx.restore();
  }
  ctx.strokeStyle = edge;
  ctx.lineWidth = Math.min(lineWidth, width);
  ctx.setLineDash(dashed ? [4, 3] : []);
  rounded(ctx, x + ctx.lineWidth / 2, y + ctx.lineWidth / 2, width - ctx.lineWidth, height - ctx.lineWidth);
  ctx.stroke();
  if (lines && lines.primary) {
    const textX = Math.max(0, x) + 4,
      room = Math.min(viewport, x + width) - textX - 4;
    const dotReserve = width >= 28 && x + width - 8 < viewport ? 10 : 0;
    ctx.font = font;
    ctx.fillStyle = textColor;
    ctx.fillText(
      fitText(ctx, lines.primary, Math.max(0, room - (retained && lines.secondary ? dotReserve : 0))),
      textX,
      y + (lines.secondary ? 16 : height / 2 + 4),
    );
    if (lines.secondary)
      ctx.fillText(fitText(ctx, lines.secondary, Math.max(0, room - (onTime ? dotReserve : 0))), textX, y + 31);
  }
  if (width >= 28 && (onTime || retained)) {
    ctx.fillStyle = statusColor;
    if (retained) ctx.fillRect(x + width - 8, y + 3, 4, 4);
    if (onTime) {
      ctx.beginPath();
      ctx.arc(x + width - 6, y + height - 5, 2, 0, Math.PI * 2);
      ctx.fill();
    }
  }
  ctx.restore();
}
// 甘特行里正时长条身的纵向几何（行内纵坐标 y 与高 height），是条身纵向位置的唯一来源：DOM 条的内联 top / height（正式计划 Bar、
// 值班台 TaskBar）、画布绘条、连线端点（GanttGraph.locations）与指针二维命中（paintedBarsAt）都读这里，样式表不再写条身的 top / height。
// current 是现行安排条（正式计划、候选、试调与值班台），planBaseline 是正式计划的原安排叠层条，candidateBaseline 是候选的原安排叠层条，trialBaseline 是试调的原安排对照条。
const barBody = {
  current: { y: 7, height: 40 },
  planBaseline: { y: 9, height: 8 },
  candidateBaseline: { y: 11, height: 7 },
  trialBaseline: { y: 55, height: 6, hitTop: 50, hitHeight: 16 },
};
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
// 指针（时间轴横坐标 pointerX、行内纵坐标 pointerY）下按绘制几何实际盖住它的全部条：body 是这一行条身的纵向几何（barBody），
// 指针不在 [body.y, body.y + body.height) 里时没有命中（条上下方露出的行底，如值班台的停机阴影，不归条）。items 是同一子行按时间排好的
// 不重叠正时长条，亚像素条保底 1px 后可能在同一像素上叠住好几条，所以返回全部命中（按时间先后）。绘制右端相对真实结束最多向右延伸 1px，
// 二分定位首个 item.end > modelStart + (pointerX - 1) / scale 后扫描至 rawX > pointerX（O(log n + k)）。
function paintedBarsAt(items, pointerX, pointerY, body, modelStart, scale, withInset = false) {
  if (pointerY < body.y || pointerY >= body.y + body.height) return [];
  const hits = [];
  for (
    let index = PlanGanttModel.firstIntersecting(items, modelStart + (pointerX - 1) / scale);
    index < items.length;
    index++
  ) {
    const item = items[index],
      geom = barGeometry(item.start, item.end, modelStart, scale, withInset);
    if (geom.rawX > pointerX) break;
    if (
      SegmentLaneModel.containsPoint2D(
        { left: geom.x, width: geom.width, top: body.y, height: body.height },
        pointerX,
        pointerY,
      )
    )
      hits.push(item);
  }
  return hits;
}
// 重叠消歧列表（GanttPresentationUI.PickList）的一项：key 是条身份，item 是这一条，label 写批次与工序；detail 写这一条的段序与真实起止
// （分段条写它自己的这一段 item.seg，整道条写整道），side 是这条所属的安排（任务或原安排行），不读裁到日期窗内的绘制区间。
function pickOption(key, item, label, side) {
  return {
    key,
    item,
    label,
    detail: item.seg
      ? SegmentLaneModel.segmentOrdinal(item.segIndex, side.occupied_segments.length, item.seg) +
        WorkbenchFormat.compactRange(item.seg.start, item.seg.end)
      : WorkbenchFormat.compactRange(side.start, side.end),
  };
}
// 一处重叠多条时悬浮提示写的摘要：重叠的总条数 count、前三条的消歧选项 preview（标题与起止，调用方只为这三条生成选项），并提示点击后选择。
function overlapText(count, preview) {
  return [
    '此处重叠 ' + count + ' 道工序，点击选择',
    ...preview.map((option) => option.label + ' · ' + option.detail),
    count > preview.length ? '另有 ' + (count - preview.length) + ' 道' : null,
  ]
    .filter(Boolean)
    .join('\n');
}
function attrSelector(attr, value) {
  return '[' + attr + '="' + CSS.escape(String(value)) + '"]';
}
// 虚拟行卸载时浏览器可能不发 blur。方向键跨屏时先等目标挂载，再同步焦点。
export function useBarFocus(board, visible, cursor, setCursor, setHover, selector) {
  const pending = React.useRef(null);
  function focusBar(rowKey, barKey, focused = true) {
    if (focused) setHover(null);
    setCursor({ rowKey, barKey, focused });
  }
  function moveBar(rowKey, barKey) {
    pending.current = { rowKey, barKey };
    focusBar(rowKey, barKey);
  }
  function blurBar() {
    if (cursor?.focused) setCursor({ ...cursor, focused: false });
  }
  React.useLayoutEffect(() => {
    const target = pending.current;
    if (!target) {
      if (!board.current?.contains(document.activeElement)) blurBar();
      return;
    }
    const shown = visible.find((entry) => entry.row.key === target.rowKey);
    if (!shown) return;
    const node = board.current.querySelector(selector(shown, target));
    if (node) {
      pending.current = null;
      node.focus({ preventScroll: true });
    }
  }, [cursor, visible]);
  return { focusBar, moveBar, blurBar };
}
// 时间轴缩放步进与板级快捷键守卫（纯 JS 单一事实源，供各甘特视图与 Node ESM 合同测试共用）：
function timelineZoomStep(zoom, direction, max) {
  return Math.max(1, Math.min(max, direction > 0 ? zoom * 2 : zoom / 2));
}
function isBoardHotkeyIgnored(event) {
  if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey) return true;
  const target = event.target;
  return Boolean(target && target.closest && target.closest('input,textarea,select,[role=dialog]'));
}
// 统一分发板级快捷键（+/-/F 缩放、/ 聚焦搜索、L 定位选中）：只对当前视图提供的动作执行 preventDefault()，返回是否已消费。
function handleBoardHotkeys(event, { zoom, maxZoom, onZoom, onFit, onSearch = null, onLocate = null }) {
  if (isBoardHotkeyIgnored(event)) return false;
  if (event.key === '+' || event.key === '=') {
    event.preventDefault();
    onZoom(timelineZoomStep(zoom, 1, maxZoom));
    return true;
  }
  if (event.key === '-') {
    event.preventDefault();
    onZoom(timelineZoomStep(zoom, -1, maxZoom));
    return true;
  }
  if (event.key === 'f' || event.key === 'F') {
    event.preventDefault();
    onFit();
    return true;
  }
  if (event.key === '/' && onSearch) {
    event.preventDefault();
    onSearch();
    return true;
  }
  if ((event.key === 'l' || event.key === 'L') && onLocate) {
    event.preventDefault();
    onLocate();
    return true;
  }
  return false;
}
// 行内逐条切换的键盘步进（四张甘特与值班台共用）：ArrowLeft / ArrowRight 前后一条，Home / End 首末一条，
// 停在两端；index 是当前一条在行内的下标（还没有游标时为 -1），count 是行内条数。其他按键为 undefined。
function stepIndex(key, index, count) {
  const next = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: count - 1 }[key];
  return next === undefined ? undefined : Math.max(0, Math.min(count - 1, next));
}
// 跨行键盘上下移动：跳过折叠组、空行与分组头，找相邻可聚焦行。
function adjacentRow(rows, fromIndex, direction, isNavigable) {
  for (let i = fromIndex + direction; i >= 0 && i < rows.length; i += direction) {
    if (isNavigable(rows[i])) return rows[i];
  }
  return null;
}
// 跨行落点：在目标行中挑中心时刻最接近当前焦点的条（保持时间轴列位置连贯）。
function nearestByTime(items, centerTime) {
  let best = items[0],
    bestDistance = Infinity;
  for (const item of items) {
    const distance = Math.abs((item.start + item.end) / 2 - centerTime);
    if (distance < bestDistance) {
      bestDistance = distance;
      best = item;
    }
  }
  return best;
}
// 二维甘特键盘步进（行内 ArrowLeft/ArrowRight/Home/End + 跨行 ArrowUp/ArrowDown 按中心时刻就近落点）：
// 返回 { row, item } 或 null；真实滚动、游标、聚焦与密集行切换由各视图各自承接。
function stepGridKey(key, { rows, row, index, itemsOf = (r) => r.items, isNavigable, fallbackTime }) {
  const items = itemsOf(row);
  const next = stepIndex(key, index, items.length);
  if (next !== undefined) return items.length ? { row, item: items[next] } : null;
  if (key !== 'ArrowUp' && key !== 'ArrowDown') return null;
  const rowIndex = rows.indexOf(row);
  const nextRow = adjacentRow(rows, rowIndex, key === 'ArrowDown' ? 1 : -1, isNavigable);
  if (!nextRow) return null;
  const currentItem = items[Math.max(0, index)];
  const center = currentItem ? (currentItem.start + currentItem.end) / 2 : fallbackTime;
  return { row: nextRow, item: nearestByTime(itemsOf(nextRow), center) };
}
const GanttPresentation = {
  PRINT_WIDTH,
  attrSelector,
  timelineZoomStep,
  isBoardHotkeyIgnored,
  handleBoardHotkeys,
  axis,
  laneResource,
  taskLines,
  palette,
  layoutPrintLane,
  paintBar,
  paintFocus,
  barBody,
  barGeometry,
  isBarPaintedInViewport,
  visiblePaintedItems,
  paintedBarsAt,
  pickOption,
  overlapText,
  stepIndex,
  adjacentRow,
  nearestByTime,
  stepGridKey,
  useCanvasPaint,
};
export {
  GanttPresentation,
  fitText,
  PRINT_WIDTH,
  attrSelector,
  timelineZoomStep,
  isBoardHotkeyIgnored,
  handleBoardHotkeys,
  axis,
  laneResource,
  taskLines,
  palette,
  layoutPrintLane,
  paintBar,
  paintFocus,
  barBody,
  barGeometry,
  isBarPaintedInViewport,
  visiblePaintedItems,
  paintedBarsAt,
  pickOption,
  overlapText,
  stepIndex,
  adjacentRow,
  nearestByTime,
  stepGridKey,
  useCanvasPaint,
};
export default GanttPresentation;
