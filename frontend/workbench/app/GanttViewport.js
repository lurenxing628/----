// 四张甘特共用的绝对中心时间视口与定位几何：扣除左侧冻结资源列后的轨道净宽与绝对时间戳锚点，
// 保证缩放、开关右侧详情抽屉、窗口 resize 与异步原安排到达时均保持中心时间不跳焦。

function trackViewport(containerWidth, labelWidth, minViewport = 80) {
  return Math.max(minViewport, containerWidth - labelWidth);
}

function centerTimeAt({ scrollLeft, viewport, trackWidth, start, end }) {
  const span = end > start ? end - start : 1;
  if (!(trackWidth > 0) || !(viewport > 0)) return start + span / 2;
  const ratio = Math.max(0, Math.min(1, (scrollLeft + viewport / 2) / trackWidth));
  return start + ratio * span;
}

function scrollLeftForCenterTime({ centerTime, viewport, trackWidth, start, end }) {
  const span = end > start ? end - start : 1;
  const maxLeft = Math.max(0, trackWidth - viewport);
  if (maxLeft === 0 || !Number.isFinite(centerTime)) return 0;
  const targetX = ((centerTime - start) / span) * trackWidth;
  return Math.max(0, Math.min(maxLeft, targetX - viewport / 2));
}

function scrollLeftForInterval({ itemStart, itemEnd, viewport, trackWidth, start, end }) {
  return scrollLeftForCenterTime({
    centerTime: (itemStart + itemEnd) / 2,
    viewport,
    trackWidth,
    start,
    end,
  });
}

function scrollTopForRow({ rowTop, viewportHeight, headerHeight = 0 }) {
  const usable = Math.max(0, viewportHeight - headerHeight);
  return Math.max(0, rowTop - usable / 3);
}

// 显式「定位到甘特画板」动作在完成板内滚动后调用，将画板容器滚入浏览器页面可视视口。
function revealBoardInPage(boardNode) {
  boardNode.scrollIntoView({ block: 'nearest', inline: 'nearest' });
}

const GanttViewport = {
  trackViewport,
  centerTimeAt,
  scrollLeftForCenterTime,
  scrollLeftForInterval,
  scrollTopForRow,
  revealBoardInPage,
};
export {
  GanttViewport,
  trackViewport,
  centerTimeAt,
  scrollLeftForCenterTime,
  scrollLeftForInterval,
  scrollTopForRow,
  revealBoardInPage,
};
export default GanttViewport;
