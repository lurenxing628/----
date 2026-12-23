import React from '../runtime/react.js';

// 主区与右侧详情两栏能否并排：容器内容宽 ≥ 主区最小可读宽 + 详情宽 + 两栏实际间距时并排，否则上下堆叠。
// 每次实测都重读容器自身的计算样式：
// - 内容宽 = 容器边框盒宽 − 左右边框 − 左右内边距（甘特展开浮层带边框与内边距，这部分不归两栏）；
// - 两栏间距取容器实际的 column-gap（各布局可以改写，报表结果区是 0）；
// - --wb-main-min / --wb-detail-w 只在 00-tokens.css 定义，JS 不另存常量；各布局容器都显式写了 gap。
function stacked(container) {
  const style = getComputedStyle(container),
    px = (value) => parseFloat(value);
  const content =
    container.getBoundingClientRect().width -
    px(style.borderLeftWidth) -
    px(style.borderRightWidth) -
    px(style.paddingLeft) -
    px(style.paddingRight);
  return (
    content <
    px(style.getPropertyValue('--wb-main-min')) + px(style.getPropertyValue('--wb-detail-w')) + px(style.columnGap)
  );
}

function observe(container) {
  const watch = { container, stacked: false };
  const sync = () => {
    watch.stacked = stacked(container);
    container.setAttribute('data-detail-stacked', watch.stacked ? 'true' : 'false');
  };
  sync();
  watch.observer = new ResizeObserver(sync);
  watch.observer.observe(container);
  return watch;
}

function release(watch) {
  watch.observer.disconnect();
  watch.container.removeAttribute('data-detail-stacked');
}

// 主区 + 详情两栏布局的唯一并排预算。ref 指向布局容器本身或其中任一元素，selector 是布局容器的选择器（按 closest 解析，含自身）。
// 容器挂载时与每次尺寸变化（ResizeObserver）都按上面的 stacked 实测：放不下时在容器上写 data-detail-stacked="true"（CSS 据此上下堆叠），
// 否则写 "false"；容器换掉或组件卸载时移除。每次提交后重新解析容器：容器随条件渲染出现、消失或更换时，观察对象跟着换。
// 返回 isStacked()：调用时读最近一次实测结果，供“详情自动滚入视口”这类时点判断；与容器同一次挂载的提交里也已是实测值。
function useDetailStack(ref, selector) {
  const watch = React.useRef(null);
  React.useLayoutEffect(() => {
    const container = ref.current && ref.current.closest(selector);
    if (watch.current && watch.current.container === container) return;
    if (watch.current) release(watch.current);
    watch.current = container ? observe(container) : null;
  });
  React.useLayoutEffect(
    () => () => {
      if (watch.current) release(watch.current);
      watch.current = null;
    },
    [],
  );
  return React.useCallback(() => watch.current !== null && watch.current.stacked, []);
}

export { useDetailStack };
