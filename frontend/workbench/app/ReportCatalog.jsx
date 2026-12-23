import React from './shared/runtime/react.js';
import { Button, ErrorBox, Page } from './ReportControls.jsx';
import { useQuery } from './shared/session/query.js';
import { useAsyncAction } from './shared/session/async-action.js';
import ReportAPI from './ReportAPI.js';
import WorkbenchTerms from './WorkbenchTerms.js';
import { Table } from './ReportTable.jsx';
import { DelayDiagnosisPanel, DELAY_DIAGNOSIS_SECTION_LABELS } from './WorkbenchDelayDiagnosis.jsx';

const options = [
  ['overdue', '超期批次'],
  ['utilization', '资源负荷 / 利用率'],
  ['downtime', '停机影响'],
  ['official-review', '正式执行复盘 / Excel'],
];
const optionLabels = Object.freeze(Object.fromEntries(options));

// 查询身份：报表种类、已提交的筛选条件（每次提交都存成新对象，同条件再提交也是一次新查询）、本表的查看状态，
// 以及查看状态所锚定的父报表票（anchor）。读取和导出归属都跟它走；同票翻页、排序不换导出身份。
// scope / snapshot 是父报表最近一次落定的读取的范围与票：父报表切专题、翻页、排序或原地刷新的读取期间两者不变，
// 本表一直挂着、不重读，报表种类、筛选和页码原地不动，照画已读回的结果；
// parentBusy（父报表读取进行中或还没有当前结果）期间发起新查询、排序、翻页和导出一律锁住。
// 查看状态（页码、条数、排序、普通报表自己钉住的子表票）锚在父报表的一张票上，渲染时就地判定、不另做事后同步：
// 父报表读回同一张票时本表不重查、页码不动；读回新票（含换了所读计划）的首帧就回到第 1 页、放弃子表旧票，
// 报表种类和筛选保留——正式执行复盘按新父票读第 1 页，普通报表不带子表票重读取新票。
// 同一报表翻页、排序、改筛选和重读期间，表格照画上一次读回的结果（request.shown），不塌高。
// 两把锁：发起新查询（换报表种类、提交统计起止日、搜索、刷新与出错重试）只在父报表或本表读取进行中锁住（queryLocked），
// 本表读取出错、父报表已落定时照样能改条件或重试；排序、翻页和导出只认当前结果（request.result），
// 父报表或本表读取进行中、还没有当前结果时一律锁住（actionLocked），不拿旧票翻页或导出。
// 父级换范围会收起目录、父报表读取失败会撤下本表，两者都放弃所绑读取；重新挂载时从头开始，不另做范围比对。
function Catalog({ scope, snapshot, parentBusy, onNavigate }) {
  const planRef = scope.plan_ref;
  const [kind, setKind] = React.useState('overdue'),
    [draft, setDraft] = React.useState({}),
    [filter, setFilter] = React.useState({}),
    [table, setTable] = React.useState(() => ({ anchor: snapshot, page: 1, size: 10 })),
    [reloadEpoch, triggerReload] = React.useReducer((value) => value + 1, 0);
  const review = kind === 'official-review';
  const view =
    table.anchor === snapshot
      ? table
      : { anchor: snapshot, page: 1, size: table.size, sort: table.sort, direction: table.direction };
  const exported = useAsyncAction([kind, filter, snapshot, reloadEpoch]);
  const exportStale = Boolean(exported.error && exported.error.code === 'snapshot_stale');
  const input = review
    ? { ...scope, page: view.page, size: view.size, snapshot_ref: snapshot, topic: 'delivery' }
    : {
        source: 'production',
        plan_ref: planRef,
        ...filter,
        page: view.page,
        size: view.size,
        sort: view.sort,
        direction: view.direction,
        snapshot_ref: view.snapshot_ref,
      };
  const request = useQuery(
    (signal) => ReportAPI.catalog(kind, input, signal),
    [kind, JSON.stringify(input), filter, snapshot, reloadEpoch],
    { keep: kind },
  );
  const response = request.result,
    shown = request.shown;
  const queryLocked = parentBusy || request.loading,
    actionLocked = queryLocked || !response;
  const sort = shown ? shown.data.page.sort[0] : { field: '', direction: 'asc' };
  function choose(next) {
    setKind(next);
    setFilter({});
    setDraft({});
    setTable({ anchor: snapshot, page: 1, size: 10 });
  }
  function submitFilter() {
    setFilter({ ...draft });
    setTable({ ...view, page: 1, snapshot_ref: undefined });
  }
  function reload() {
    setTable({ ...view, page: 1, snapshot_ref: undefined });
    triggerReload();
  }
  // 同票翻页、排序：普通报表钉住当前结果的子表票，正式执行复盘的票就是父报表的票。
  const turn = (patch) =>
    setTable(review ? { ...view, ...patch } : { ...view, ...patch, snapshot_ref: response.meta.snapshot_ref });
  function download() {
    if (exportStale) return;
    return exported.run(async (signal) => {
      const result = await ReportAPI.download(
        '/api/workbench/v1/reports/' + kind + '/export',
        { ...input, snapshot_ref: response.meta.snapshot_ref, format: 'xlsx' },
        signal,
      );
      return WorkbenchTerms.download_started(result.filename) + '（完整范围）。';
    });
  }
  const empty = {
    title: '当前范围没有结果',
    hint: review ? '当前正式计划里没有符合范围的工序。' : '调整统计日期或搜索条件后重新查询。',
  };
  return (
    <section aria-label="其他报表列表">
      <div className="rw-table-heading">
        <div className="rw-filters rw-filters-start">
          <label>
            报表
            <select
              aria-label="其他报表"
              value={kind}
              disabled={queryLocked}
              onChange={(event) => choose(event.target.value)}
            >
              {options.map(([key, label]) => (
                <option value={key} key={key}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          {['utilization', 'downtime'].includes(kind) && (
            <>
              <label>
                统计起日
                <input
                  type="date"
                  aria-label="统计起日"
                  value={draft.window_date_from || ''}
                  onChange={(event) => setDraft((old) => ({ ...old, window_date_from: event.target.value }))}
                />
              </label>
              <label>
                止日
                <input
                  type="date"
                  aria-label="统计止日"
                  value={draft.window_date_to || ''}
                  onChange={(event) => setDraft((old) => ({ ...old, window_date_to: event.target.value }))}
                />
              </label>
              <Button icon="search" aria-label="读取报表范围" disabled={queryLocked} onClick={submitFilter} />
            </>
          )}
          {!review && (
            <>
              <label>
                搜索
                <input
                  type="search"
                  aria-label="搜索报表"
                  value={draft.query || ''}
                  onChange={(event) => setDraft((old) => ({ ...old, query: event.target.value }))}
                  onKeyDown={(event) => {
                    if (event.key === 'Enter' && !queryLocked) submitFilter();
                  }}
                />
              </label>
              <Button icon="search" aria-label="搜索报表结果" disabled={queryLocked} onClick={submitFilter} />
              <label>
                排序
                <select
                  aria-label="报表排序列"
                  value={view.sort || sort.field}
                  disabled={actionLocked}
                  onChange={(event) => turn({ page: 1, sort: event.target.value })}
                >
                  {(shown ? shown.data.columns : []).map((column) => (
                    <option key={column.key} value={column.key}>
                      {column.label}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                顺序
                <select
                  aria-label="报表排序方向"
                  value={view.direction || sort.direction}
                  disabled={actionLocked}
                  onChange={(event) => turn({ page: 1, direction: event.target.value })}
                >
                  <option value="asc">升序</option>
                  <option value="desc">降序</option>
                </select>
              </label>
            </>
          )}
          {!review && (
            <Button
              icon="refresh-cw"
              aria-label="刷新其他报表"
              busy={request.loading}
              disabled={queryLocked}
              onClick={reload}
            />
          )}
          <Button
            transfer="export"
            busy={exported.busy}
            disabled={actionLocked || exportStale}
            reason={
              exportStale
                ? '当前报表数据已更新，请先刷新后再导出。'
                : response && !response.data.page.total
                  ? '当前范围没有可导出的结果。'
                  : ''
            }
            onClick={download}
          >
            导出 XLSX
          </Button>
        </div>
      </div>
      <ErrorBox error={request.error || exported.error} />
      {!review && (request.error || exported.error) && (
        <Button icon="refresh-cw" disabled={queryLocked} onClick={reload}>
          刷新报表
        </Button>
      )}
      {exported.notice && <p role="status">{exported.notice}</p>}
      {request.loading && <p role="status">正在读取报表…</p>}
      {shown && (
        <>
          <p>
            {shown.data.data_gaps.join(' ')}
            {shown.data.scope.window_date_from
              ? ' 统计范围：' + shown.data.scope.window_date_from + ' 至 ' + shown.data.scope.window_date_to
              : ''}
          </p>
          <Table data={shown.data} title={'当前筛选范围的' + optionLabels[kind]} busy={actionLocked} empty={empty} />
          {kind === 'overdue' &&
            (() => {
              const diagnosed = shown.data.rows.filter((row) => row.delay_diagnosis);
              if (!diagnosed.length) return null;
              return (
                <details className="wb-delay-diag-catalog">
                  <summary>{DELAY_DIAGNOSIS_SECTION_LABELS.title + '明细（本页 ' + diagnosed.length + ' 批）'}</summary>
                  <div className="wb-delay-diag-catalog-list">
                    {diagnosed.map((row) => (
                      <div key={row.batch_ref} className="wb-delay-diag-catalog-item">
                        <h4>
                          {row.batch_label}
                          {row.part_name ? ' · ' + row.part_name : ''}
                        </h4>
                        <DelayDiagnosisPanel
                          diagnosis={row.delay_diagnosis}
                          disabled={actionLocked || !onNavigate}
                          onNavigateTarget={onNavigate}
                        />
                      </div>
                    ))}
                  </div>
                </details>
              );
            })()}
        </>
      )}
      <Page
        page={shown ? shown.data.page : { number: view.page, size: view.size }}
        onChange={turn}
        busy={actionLocked}
      />
    </section>
  );
}

export default Catalog;
