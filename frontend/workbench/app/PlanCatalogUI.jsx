import React from './shared/runtime/react.js';
import { Button, ErrorBox, Issues } from './ResourceControls.jsx';
import { useQuery } from './shared/session/query.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import APSPlanAPI from './PlanAPI.js';
import PlanSelectionModel from './PlanSelectionModel.js';
import WorkbenchControls from './WorkbenchControls.jsx';

function Identity({ plan }) {
  const T = WorkbenchTerms;
  return (
    <span className={'plan-state' + (plan.is_current_official ? ' official' : '')}>
      {plan.is_current_official ? T.current_official : T.historical_official}
    </span>
  );
}
// 目录状态由计划页外层持有：换计划时计划会话按计划身份整份重建（目录跟着重新挂载），目录的分页、折叠、读取和默认最新头留在这里，
// 不随之重来。跟随最新态不把自动解析出的计划写死为固定 plan_ref，目录刷新或发布新版后自动跟上最新正式头。Catalog 只按这份状态渲染。
function useCatalog({ selectedRef, autoSelect, onSelect }) {
  const [pages, setPages] = React.useState([{}]),
    [index, setIndex] = React.useState(0);
  const [paused, setPaused] = React.useState(false),
    [collapsed, setCollapsed] = React.useState(!!selectedRef);
  const [latestPlan, setLatestPlan] = React.useState(null);
  const prevAutoRef = React.useRef(null),
    section = React.useRef(null),
    restoreFocus = React.useRef(null);
  const scope = React.useMemo(() => ({ collection: 'history', size: 20, ...pages[index] }), [pages, index]);
  const read = useQuery((signal) => APSPlanAPI.catalog(scope, signal), [scope], { enabled: !paused });
  const result = read.result,
    data = result && result.data;
  const defaultPlan = index === 0 && data && !read.error ? PlanSelectionModel.defaultPlan(data.plans) : latestPlan;
  React.useEffect(() => {
    if (!data || read.loading || read.error || index !== 0) return;
    setLatestPlan(PlanSelectionModel.defaultPlan(data.plans));
  }, [data, read.loading, read.error, index]);
  React.useEffect(() => {
    if (!autoSelect || selectedRef) {
      prevAutoRef.current = null;
      return;
    }
    const nextRef = defaultPlan ? defaultPlan.plan_ref : null;
    if (prevAutoRef.current === null && nextRef !== null) setCollapsed(true);
    prevAutoRef.current = nextRef;
  }, [autoSelect, selectedRef, defaultPlan]);
  // 选中后的那次提交接回焦点：换版时目录随会话新挂载，原地固定正在查看的这一版时 selectedRef 不变、目录不重挂载，两种都在这里交还。
  React.useLayoutEffect(() => {
    const target = restoreFocus.current;
    if (target === null) return;
    restoreFocus.current = null;
    section.current.querySelector(target).focus();
  });
  function choose(plan) {
    // 从列表选中时列表收起，焦点交给展开按钮；从计划下拉框选中时交还下拉框。
    const active = document.activeElement;
    restoreFocus.current = !active
      ? null
      : active.closest('.plan-catalog-scroll')
        ? '[aria-label="展开计划列表"]'
        : active.closest('.plan-catalog-picker')
          ? '[aria-label="切换所选计划"]'
          : null;
    setCollapsed(true);
    onSelect(plan);
  }
  function refresh() {
    setPages([{}]);
    setIndex(0);
    setPaused(false);
    read.reload();
  }
  function followLatest() {
    setCollapsed(true);
    refresh();
  }
  function next() {
    const page = { cursor: data.page.next_cursor, snapshot_ref: result.meta.snapshot_ref };
    setPages((current) =>
      current
        .slice(0, index + 1)
        .map((item) => ({ ...item, snapshot_ref: result.meta.snapshot_ref }))
        .concat(page),
    );
    setIndex(index + 1);
  }
  return {
    read,
    index,
    setIndex,
    paused,
    setPaused,
    collapsed,
    setCollapsed,
    section,
    choose,
    refresh,
    followLatest,
    next,
    defaultPlan,
  };
}
const choiceText = (plan) => plan.display_name + ' · ' + WorkbenchTerms.plan_version(plan.version);
// selectedRef 是页面正在展示的计划（列表行标 aria-current，下拉框显示它）；单选只勾在用户主动点选固定的那一版（pinned）上：
// 跟随最新或跨页带来的版本都不勾，点列表里任何一版（包括正在展示的这一版）都交给 onSelect 固定它。
// 页面带着 plan_ref（hasExplicitPlan：跨页带来或目录固定）时给出「跟随最新正式计划」回到跟随最新。
function Catalog({ catalog, selectedRef, pinned, hasExplicitPlan, onFollowLatest, actions, navigation }) {
  const { read, index, paused, collapsed, choose, refresh } = catalog;
  const result = read.result,
    data = result && result.data;
  return (
    <section ref={catalog.section} className="plan-catalog" aria-label="排产方案列表" data-collapsed={collapsed}>
      <div className="plan-toolbar plan-catalog-toolbar">
        {navigation}
        <label className="plan-catalog-picker">
          计划{' '}
          <select
            aria-label="切换所选计划"
            value={selectedRef || ''}
            disabled={read.loading || !!read.error}
            onChange={(event) => {
              const plan = data && data.plans.find((item) => item.plan_ref === event.target.value);
              if (plan) choose(plan);
            }}
          >
            <option value="" disabled>
              请选择计划
            </option>
            {selectedRef && (!data || !data.plans.some((plan) => plan.plan_ref === selectedRef)) && (
              <option value={selectedRef}>已选计划（在其他页）</option>
            )}
            {data &&
              data.plans.map((plan) => (
                <option key={plan.plan_ref} value={plan.plan_ref}>
                  {choiceText(plan)}
                  {plan.is_current_official ? ' · ' + WorkbenchTerms.current_official : ''}
                </option>
              ))}
          </select>
        </label>
        {hasExplicitPlan && (
          <Button icon="refresh-cw" onClick={onFollowLatest}>
            跟随最新正式计划
          </Button>
        )}
        <div className="plan-catalog-actions">
          {actions}
          {!collapsed && (
            <Button
              className="btn plan-icon"
              icon="refresh-cw"
              aria-label="刷新计划列表"
              busy={read.loading}
              onClick={() => refresh()}
            />
          )}
          {read.loading && (
            <Button
              icon="x"
              className="btn plan-icon"
              aria-label="取消列表读取"
              onClick={() => catalog.setPaused(true)}
            />
          )}
          <Button
            icon="chevron-down"
            className={'btn plan-icon' + (collapsed ? '' : ' plan-up')}
            aria-label={collapsed ? '展开计划列表' : '收起计划列表'}
            aria-expanded={!collapsed}
            onClick={() => catalog.setCollapsed(!collapsed)}
          />
        </div>
      </div>
      <ErrorBox error={read.error} />
      {(read.error || paused) && (
        <div className="plan-pager">
          <span>{paused ? '计划列表读取已取消。' : '计划列表没有读成功，已选的计划没有变。'}</span>
          <Button icon="refresh-cw" onClick={() => refresh()}>
            刷新列表
          </Button>
        </div>
      )}
      {result && <Issues issues={result.warnings} />}
      {!collapsed && (
        <div className="plan-catalog-scroll wb-table-frame" data-wb-scroll-key="plan-catalog" data-sticky-head>
          <table className="wb-table" aria-label="可选排产方案" aria-busy={read.loading}>
            <caption className="wb-visually-hidden">可选排产方案</caption>
            <thead>
              <tr>
                <th className="wb-col-key" scope="col">
                  计划 / 方案
                </th>
                <th scope="col">版本</th>
                <th scope="col">类型</th>
              </tr>
            </thead>
            <tbody>
              {data &&
                data.plans.map((plan) => (
                  <tr key={plan.plan_ref} aria-current={plan.plan_ref === selectedRef ? 'true' : undefined}>
                    <td className="wb-col-key">
                      <label>
                        <input
                          type="radio"
                          name="plan-choice"
                          aria-label={'选择 ' + choiceText(plan)}
                          checked={pinned && plan.plan_ref === selectedRef}
                          onChange={() => choose(plan)}
                        />
                        <strong>{plan.display_name}</strong>
                      </label>
                    </td>
                    <td>{String(plan.version)}</td>
                    <td>
                      <Identity plan={plan} />
                    </td>
                  </tr>
                ))}
              {(!data || !data.plans.length) && (
                <tr>
                  <td colSpan={3}>
                    <WorkbenchControls.EmptyState
                      kind={read.loading ? 'loading' : 'empty'}
                      title={
                        read.loading
                          ? '正在读取计划列表…'
                          : paused
                            ? '读取已取消'
                            : read.error
                              ? '计划列表读取失败'
                              : '本页没有计划记录。'
                      }
                    />
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}
      {data && !collapsed && (
        <div className="plan-pager">
          {selectedRef && !data.plans.some((plan) => plan.plan_ref === selectedRef) && (
            <span className="plan-muted">已选计划不在本段，选择保持不变</span>
          )}
          <WorkbenchControls.Pager
            mode="cursor"
            page={index + 1}
            label="计划列表"
            busy={read.loading}
            hasPrevious={index > 0}
            hasNext={data.page.has_more}
            onPrevious={() => catalog.setIndex(index - 1)}
            onNext={catalog.next}
          />
        </div>
      )}
    </section>
  );
}
const PlanCatalogUI = { Catalog, useCatalog };
export { PlanCatalogUI, Catalog, useCatalog };
export default PlanCatalogUI;
