import React from './shared/runtime/react.js';
import { Page } from './ReportControls.jsx';
import { Button, ErrorBox } from './ResourceControls.jsx';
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
// 以及查看状态所锚定的父报表读取基线（basisKey = planRef|asOf|sourceStamp）。
// 父报表读回同一基线时本表不重查、页码不动；读回新基线（含换了所读计划或刷新时间/版本戳）的首帧就回到第 1 页，
// 报表种类和筛选保留。导出与父表共享相同的无状态 as_of + source_stamp 一致性校验。
// 同一报表翻页、排序、改筛选和重读期间，表格照画上一次读回的结果（request.shown），不塌高。
// 两把锁：发起新查询只在父报表或本表读取进行中锁住（queryLocked）；排序、翻页和导出只认当前结果（request.result），
// 父报表或本表读取进行中、还没有当前结果时一律锁住（actionLocked）。
function Catalog({ scope, asOf, sourceStamp, parentBusy, onNavigate }) {
  const planRef = scope.plan_ref;
  const basisKey = `${planRef}|${asOf}|${sourceStamp}`;
  const [kind, setKind] = React.useState('overdue'),
    [draft, setDraft] = React.useState({}),
    [filter, setFilter] = React.useState({}),
    [table, setTable] = React.useState(() => ({ anchor: basisKey, page: 1, size: 10 })),
    [reloadEpoch, triggerReload] = React.useReducer((value) => value + 1, 0);
  const review = kind === 'official-review';
  const view =
    table.anchor === basisKey
      ? table
      : { anchor: basisKey, page: 1, size: table.size, sort: table.sort, direction: table.direction };
  const exported = useAsyncAction([kind, filter, basisKey, reloadEpoch]);
  const exportStale = Boolean(exported.error && exported.error.code === 'snapshot_stale');
  const input = review
    ? { ...scope, page: view.page, size: view.size, topic: 'delivery' }
    : {
        source: 'production',
        plan_ref: planRef,
        ...filter,
        page: view.page,
        size: view.size,
        sort: view.sort,
        direction: view.direction,
      };
  const request = useQuery(
    (signal) => ReportAPI.catalog(kind, input, signal),
    [kind, JSON.stringify(input), filter, basisKey, reloadEpoch],
    { keep: kind },
  );
  const response = request.result,
    shown = request.shown;
  const queryLocked = parentBusy || request.loading,
    actionLocked = queryLocked || !response;
  const sort = shown ? shown.data.page.sort[0] : { field: '', direction: 'asc' };
  const settledPage = response ? response.data.page : null;
  const settledSort = settledPage ? settledPage.sort[0] : null;
  const effectiveView = settledPage
    ? {
        anchor: basisKey,
        page: settledPage.number,
        size: settledPage.size,
        sort: settledSort.field,
        direction: settledSort.direction,
      }
    : view;
  function choose(next) {
    setKind(next);
    setFilter({});
    setDraft({});
    setTable({ anchor: basisKey, page: 1, size: 10 });
  }
  function submitFilter(event) {
    event.preventDefault();
    setFilter({ ...draft });
    setTable({ ...effectiveView, page: 1 });
  }
  function reload() {
    setTable({ ...effectiveView, page: 1 });
    triggerReload();
  }
  const turn = (patch) => setTable({ ...effectiveView, ...patch });
  function download() {
    if (exportStale) return;
    const exportInput = review
      ? {
          ...scope,
          page: effectiveView.page,
          size: effectiveView.size,
          sort: effectiveView.sort,
          direction: effectiveView.direction,
          topic: 'delivery',
        }
      : {
          source: 'production',
          plan_ref: planRef,
          ...filter,
          page: effectiveView.page,
          size: effectiveView.size,
          sort: effectiveView.sort,
          direction: effectiveView.direction,
        };
    return exported.run(async (signal) => {
      const result = await ReportAPI.download(
        '/api/workbench/v1/reports/' + kind + '/export',
        {
          ...exportInput,
          as_of: response.meta.as_of,
          source_stamp: response.meta.source_stamp,
          format: 'xlsx',
        },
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
        <form className="rw-filters rw-filters-start" onSubmit={submitFilter}>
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
                />
              </label>
              <Button icon="search" type="submit" disabled={queryLocked}>
                查询
              </Button>
              <label>
                排序
                <select
                  aria-label="报表排序列"
                  value={effectiveView.sort || sort.field}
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
                  value={effectiveView.direction || sort.direction}
                  disabled={actionLocked}
                  onChange={(event) => turn({ page: 1, direction: event.target.value })}
                >
                  <option value="asc">升序</option>
                  <option value="desc">降序</option>
                </select>
              </label>
            </>
          )}
          {!review && <Button icon="refresh-cw" aria-label="刷新其他报表" disabled={queryLocked} onClick={reload} />}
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
        </form>
      </div>
      <ErrorBox error={request.error || exported.error} />
      {((!review && (request.error || exported.error)) || exportStale) && (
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
      {shown && <Page page={shown.data.page} onChange={turn} busy={actionLocked} />}
    </section>
  );
}

export default Catalog;
