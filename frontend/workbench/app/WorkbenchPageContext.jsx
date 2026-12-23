import React from './shared/runtime/react.js';

const Remember = React.createContext(null);
const noop = () => {};
const DEFAULT_LOCATE = Object.freeze({
  scrollRestored: true,
  savedScroll: () => false,
  locateBoard: false,
  consumeLocateBoard: noop,
  consumeEntry: noop,
  unlockSidebar: noop,
});
const PageLocate = React.createContext(DEFAULT_LOCATE);

// usePageLocate() 交出本条目一次性的入口定位：scrollRestored / locateBoard / consumeLocateBoard 管跨页定位甘特；
// savedScroll(key) 说明本条目是否记下了那个 data-wb-scroll-key 容器的位置——记下了的，恢复后它的视口归壳层，页面不再自己滚它；
// consumeEntry(keys) 在页面打开新增窗后立即把一次性建单意图键（如 ['create_part_ref']、['batch_ref', 'operation_ref']）
// 从当前历史条目剥掉，F5 不再重复弹窗；
// unlockSidebar() 由页面在用户主动改了侧栏记忆键（筛选、搜索、翻页、排序、切专题或子签、固定版本、跟随最新正式计划、
// 清除钻取范围等）的事件处理里同步调用；没改变侧栏记忆键的操作（原地刷新、出错重试、同值点选、只开关不进记忆的弹窗）不调用。
// 经前进后退、页内返回或跨页钻取进入的条目带着侧栏锁，被动首读、刷新、窗口变化不写侧栏记忆；这一调用只登记解锁意图并撤销旧快照的
// 发布资格，等页面交来改键后新读取落定的可发布快照（useSnapshot），壳层才把新状态与解锁一并写进当前条目、发布侧栏记忆。
// 页面停在没固定的跨页钻取里时（外来版本、单任务范围），局部翻页筛选不调用。
function Provider({
  remember,
  scrollRestored,
  savedScroll,
  locateBoard,
  consumeLocateBoard,
  consumeEntry,
  unlockSidebar,
  children,
}) {
  const locate = React.useMemo(
    () => ({ scrollRestored, savedScroll, locateBoard, consumeLocateBoard, consumeEntry, unlockSidebar }),
    [scrollRestored, savedScroll, locateBoard, consumeLocateBoard, consumeEntry, unlockSidebar],
  );
  return (
    <Remember.Provider value={remember}>
      <PageLocate.Provider value={locate}>{children}</PageLocate.Provider>
    </Remember.Provider>
  );
}

// 页面发布自己的快照：enabled 为真时写进当前历史条目（F5、前进后退、页内返回恢复它）。publishSidebar 为真（默认）表示页面主读
// 已落定有效结果，这份快照同时进侧栏记忆；主读还没落定、只想先记下入口意图时传 false，只写当前历史条目。
function useSnapshot(value, enabled = true, { publishSidebar = true } = {}) {
  const remember = React.useContext(Remember),
    serialized = JSON.stringify(value);
  React.useLayoutEffect(() => {
    if (remember && enabled) remember(value, publishSidebar);
  }, [remember, serialized, enabled, publishSidebar]);
}

function usePageLocate() {
  return React.useContext(PageLocate);
}

const WorkbenchPageContext = { Provider, useSnapshot, usePageLocate };
export { Provider, useSnapshot, usePageLocate, WorkbenchPageContext };
export default WorkbenchPageContext;
