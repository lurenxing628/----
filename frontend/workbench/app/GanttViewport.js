// 四张甘特共用的绝对中心时间视口与定位几何：扣除左侧冻结资源列后的轨道净宽与绝对时间戳锚点，
// 保证缩放、开关右侧详情抽屉、窗口 resize 与异步原安排到达时均保持中心时间不跳焦。
import React from './shared/runtime/react.js';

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

// 四张甘特共用的稳定中心时间钩子：正常滚动/平移/定位时同步记录绝对中心时刻；窗口拉宽导致浏览器在新轨道提交前
// 先夹小 node.scrollLeft（实测 clientWidth 与已提交容器宽度不一致）时拒绝覆盖稳定中心，待新轨道布局完成后
// 按旧稳定中心与新几何恢复 scrollLeft；打印期间冻结屏幕中心，退出打印后按新几何恢复；canLocate 供各甘特
// 在执行期核验布局宽度已对齐且非打印后再落点并消费定位请求。
function useGanttCenter(board, { containerWidth, viewport, trackWidth, start, end, printing }, sync) {
  const stable = React.useRef(null);
  const printingRef = React.useRef(printing);
  printingRef.current = printing;

  const isPrinting = () =>
    printingRef.current ||
    (typeof window !== 'undefined' && typeof window.matchMedia === 'function' && window.matchMedia('print').matches);

  const ready =
    !printing && containerWidth > 0 && viewport > 0 && trackWidth > 0 && Number.isFinite(start) && Number.isFinite(end);

  const canLocate = React.useCallback(() => {
    const node = board.current;
    return Boolean(node && !isPrinting() && containerWidth > 0 && node.clientWidth === containerWidth);
  }, [board, containerWidth, printing]);

  const record = React.useCallback(() => {
    const node = board.current;
    const prev = stable.current;
    if (!node || !prev || isPrinting()) return;
    if (node.clientWidth !== prev.containerWidth) return;
    prev.centerTime = centerTimeAt({
      scrollLeft: node.scrollLeft,
      viewport: prev.viewport,
      trackWidth: prev.trackWidth,
      start: prev.start,
      end: prev.end,
    });
  }, [board]);

  const reset = React.useCallback((nextCenterTime = null) => {
    const centerTime = Number.isFinite(nextCenterTime) ? nextCenterTime : null;
    if (stable.current) {
      stable.current.centerTime = centerTime;
    } else if (centerTime !== null) {
      stable.current = {
        containerWidth: 0,
        viewport: 0,
        trackWidth: 0,
        start: 0,
        end: 0,
        wasPrinting: false,
        centerTime,
      };
    }
  }, []);

  React.useLayoutEffect(() => {
    const node = board.current;
    if (!node || !ready) return;
    if (node.clientWidth !== containerWidth) return;
    const prev = stable.current;
    const geometryChanged =
      !prev ||
      prev.viewport !== viewport ||
      prev.trackWidth !== trackWidth ||
      prev.start !== start ||
      prev.end !== end ||
      prev.wasPrinting;
    if (prev && prev.centerTime !== null && geometryChanged) {
      const nextLeft = scrollLeftForCenterTime({
        centerTime: prev.centerTime,
        viewport,
        trackWidth,
        start,
        end,
      });
      if (Math.abs(node.scrollLeft - nextLeft) > 0.5) {
        node.scrollLeft = nextLeft;
      }
      sync(node);
    }
    stable.current = {
      containerWidth,
      viewport,
      trackWidth,
      start,
      end,
      wasPrinting: false,
      centerTime: centerTimeAt({
        scrollLeft: node.scrollLeft,
        viewport,
        trackWidth,
        start,
        end,
      }),
    };
  }, [board, containerWidth, viewport, trackWidth, start, end, printing, ready]);

  React.useLayoutEffect(() => {
    if (printing && stable.current) {
      stable.current.wasPrinting = true;
    }
  }, [printing]);

  return { record, reset, canLocate };
}

const GanttViewport = {
  trackViewport,
  centerTimeAt,
  scrollLeftForCenterTime,
  scrollLeftForInterval,
  scrollTopForRow,
  revealBoardInPage,
  useGanttCenter,
};
export {
  GanttViewport,
  trackViewport,
  centerTimeAt,
  scrollLeftForCenterTime,
  scrollLeftForInterval,
  scrollTopForRow,
  revealBoardInPage,
  useGanttCenter,
};
export default GanttViewport;
