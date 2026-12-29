import { Dialog as AdoptionDialog, Notice as AdoptionNotice } from './CalibrationAdoptionControls.jsx';
import { useSession as useAdoptionSession } from './CalibrationAdoptionState.js';
import CalibrationAPI from './CalibrationAPI.js';
import CalibrationControls from './CalibrationControls.jsx';
import CalibrationDetail from './CalibrationDetail.jsx';
import { ProcessDetailView } from './ProcessDetail.jsx';
import { EmptyState, useFormErrorReveal } from './ResourceControls.jsx';
import React from './shared/runtime/react.js';
import WorkbenchCaption from './WorkbenchCaption.jsx';
import WorkbenchFormat from './WorkbenchFormat.js';
import WorkbenchPageContext from './WorkbenchPageContext.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';

const defaultSamplePaging = { excluded_page: 1, excluded_size: 10 };

function samplePagingFromDetail(detailResponse) {
  const pages = detailResponse && detailResponse.data && detailResponse.data.sample_pages;
  if (!pages) return defaultSamplePaging;
  return {
    excluded_page: pages.excluded.number,
    excluded_size: pages.excluded.size,
  };
}

function Workspace({ initialContext, initialInput, onNavigate }) {
  const A = CalibrationAPI,
    C = CalibrationControls;
  const { Button, ErrorBox } = C;
  const [part, setPart] = React.useState(null);
  const [input, setInput] = React.useState(initialInput);
  const [queryDraft, setQueryDraft] = React.useState(initialInput.query);
  const [widths, setWidths] = React.useState(initialContext.table_widths || {});
  const [selected, setSelected] = React.useState(initialContext.selected || null),
    [sampleRef, setSample] = React.useState(initialContext.sample_ref || null),
    [samplePaging, setSamplePaging] = React.useState(defaultSamplePaging);
  const [format, setFormat] = React.useState('csv');
  const [notice, setNotice] = React.useState(''),
    [error, setError] = React.useState(null),
    [downloading, setDownloading] = React.useState(false);
  const [staleError, setStaleError] = React.useState(null);
  const stale = staleError !== null;
  // 改变侧栏记忆键（筛选、排序、分页、所选建议与完工记录、列宽）的用户操作同步解开本条目的侧栏锁；
  // 读回后退选、采用后刷新等由读取结算触发的改动不解锁。
  const { unlockSidebar } = WorkbenchPageContext.usePageLocate();
  const [listState, setListState] = React.useState({ loading: true, result: null, error: null });
  const [detailState, setDetailState] = React.useState({ loading: false, result: null, error: null });
  const downloadAbort = React.useRef(null),
    listAbortRef = React.useRef(null),
    detailAbortRef = React.useRef(null);
  const mountedRef = React.useRef(true),
    listGenRef = React.useRef(0),
    detailGenRef = React.useRef(0);
  const selectedRef = React.useRef(selected),
    sampleRefRef = React.useRef(sampleRef),
    samplePagingRef = React.useRef(samplePaging),
    inputRef = React.useRef(input),
    listResultRef = React.useRef(null),
    staleRef = React.useRef(false),
    listPaneRef = React.useRef(null),
    openerRef = React.useRef(null);
  const [detailFocus, setDetailFocus] = React.useState(false);
  selectedRef.current = selected;
  sampleRefRef.current = sampleRef;
  samplePagingRef.current = samplePaging;
  inputRef.current = input;
  listResultRef.current = listState.result;
  const result = listState.result,
    data = result && result.data;
  const currentPage = data ? data.page.number : input.page;
  const pageRef = React.useRef(currentPage);
  pageRef.current = currentPage;
  const bound = {
    ...input,
    page: currentPage,
    ...(result ? { as_of: result.meta.as_of, source_stamp: result.meta.source_stamp } : {}),
  };
  // 页面记忆和「执行复盘」的返回链接是同一份状态。
  const remembered = data
    ? {
        scope: Object.fromEntries(
          Object.entries(input).filter(
            ([key]) => !['page', 'size', 'sort', 'direction', 'as_of', 'source_stamp'].includes(key),
          ),
        ),
        table: { page: currentPage, size: input.size, sort: input.sort, direction: input.direction },
        selected,
        sample_ref: sampleRef,
        table_widths: widths,
      }
    : null;
  WorkbenchPageContext.useSnapshot(
    remembered,
    !!data &&
      !listState.loading &&
      !listState.error &&
      !stale &&
      (!selected || (!!detailState.result && !detailState.loading && !detailState.error)),
  );
  function abortDetailRead() {
    detailGenRef.current += 1;
    if (detailAbortRef.current) {
      detailAbortRef.current.abort();
      detailAbortRef.current = null;
    }
  }
  function abortAllReads() {
    listGenRef.current += 1;
    if (listAbortRef.current) {
      listAbortRef.current.abort();
      listAbortRef.current = null;
    }
    abortDetailRead();
  }
  function cancelDownload() {
    if (downloadAbort.current) {
      downloadAbort.current.abort();
      downloadAbort.current = null;
    }
    setDownloading(false);
  }
  async function loadDetail(templateRef, listResponse, expectedInput, paging) {
    abortDetailRead();
    const detailGen = detailGenRef.current;
    const nextBound = {
      ...expectedInput,
      page: listResponse.data.page.number,
      as_of: listResponse.meta.as_of,
      source_stamp: listResponse.meta.source_stamp,
    };
    const detailController = new AbortController();
    detailAbortRef.current = detailController;
    setDetailState((old) => ({ loading: true, result: old.result, error: null }));
    try {
      const nextDetail = await A.detail(templateRef, nextBound, detailController.signal, paging);
      if (
        !mountedRef.current ||
        detailGenRef.current !== detailGen ||
        detailController.signal.aborted ||
        selectedRef.current !== templateRef ||
        inputRef.current !== expectedInput
      )
        return;
      detailAbortRef.current = null;
      const syncedPaging = samplePagingFromDetail(nextDetail);
      samplePagingRef.current = syncedPaging;
      setSamplePaging(syncedPaging);
      setDetailState({ loading: false, result: nextDetail, error: null });
    } catch (detailErr) {
      if (!mountedRef.current || detailGenRef.current !== detailGen || detailController.signal.aborted) return;
      detailAbortRef.current = null;
      setDetailState({ loading: false, result: null, error: routeReadError(detailErr) });
    }
  }
  async function loadWorkspace(nextInput, resetStale) {
    abortAllReads();
    const listGen = listGenRef.current;
    const controller = new AbortController();
    listAbortRef.current = controller;
    inputRef.current = nextInput;
    listResultRef.current = null;
    if (resetStale) {
      staleRef.current = false;
      setStaleError(null);
    }
    setInput(nextInput);
    setListState({ loading: true, result: null, error: null });
    setDetailState({ loading: false, result: null, error: null });
    const targetSelected = selectedRef.current;
    let nextList;
    try {
      nextList = await A.readView(nextInput, controller.signal, targetSelected);
    } catch (listErr) {
      if (mountedRef.current && listGenRef.current === listGen && !controller.signal.aborted) {
        listAbortRef.current = null;
        setListState({ loading: false, result: null, error: routeReadError(listErr) });
      }
      return;
    }
    if (!mountedRef.current || listGenRef.current !== listGen || controller.signal.aborted) return;
    listAbortRef.current = null;
    pageRef.current = nextList.data.page.number;
    listResultRef.current = nextList;
    setListState({ loading: false, result: nextList, error: null });
    // 读取期间关掉了详情就按现在的选择，不再动它。
    if (targetSelected === null || selectedRef.current !== targetSelected) return;
    // 所选建议已离开当前筛选（后端按完整筛选结果核对）：和新列表一起当场退选、收起详情，不发详情读取。
    if (!nextList.data.checked_suggestion.in_scope) {
      selectTemplate(null);
      return;
    }
    if (staleRef.current) return;
    await loadDetail(targetSelected, nextList, nextInput, {
      ...samplePagingRef.current,
      sample_ref: sampleRefRef.current,
    });
  }
  React.useLayoutEffect(() => {
    if (!selected) {
      openerRef.current = null;
      return;
    }
    if (openerRef.current && openerRef.current.isConnected) return;
    openerRef.current =
      (listPaneRef.current && listPaneRef.current.querySelector('tr[data-selected="true"] .wb-col-actions button')) ||
      null;
  }, [selected, data]);
  function selectTemplate(value) {
    if (!value) setDetailFocus(false);
    if (value === selectedRef.current) {
      sampleRefRef.current = null;
      setSample(null);
      return;
    }
    selectedRef.current = value;
    sampleRefRef.current = null;
    samplePagingRef.current = defaultSamplePaging;
    setSelected(value);
    setSample(null);
    setSamplePaging(defaultSamplePaging);
    const currentList = listResultRef.current;
    if (!value || !currentList || staleRef.current) {
      abortDetailRead();
      setDetailState({ loading: false, result: null, error: null });
      return;
    }
    setDetailState({ loading: true, result: null, error: null });
    void loadDetail(value, currentList, inputRef.current, { ...defaultSamplePaging, sample_ref: null });
  }
  function pageSamples(patch) {
    const currentSelected = selectedRef.current;
    const currentList = listResultRef.current;
    if (!currentSelected || !currentList || staleRef.current) return;
    const nextPaging = { ...samplePagingRef.current };
    if (patch.size !== undefined) nextPaging.excluded_size = patch.size;
    if (patch.page !== undefined) nextPaging.excluded_page = patch.page;
    samplePagingRef.current = nextPaging;
    setSamplePaging(nextPaging);
    void loadDetail(currentSelected, currentList, inputRef.current, { ...nextPaging, sample_ref: null });
  }
  // 列表、详情、逐次报工与导出共用一份快照；过期由页面接管，其他失败留在发起处。
  function routeReadError(problem) {
    if (problem.name === 'AbortError') return null;
    if (problem.code !== 'snapshot_stale') return problem;
    staleRef.current = true;
    setStaleError(problem);
    return null;
  }
  async function stageRefresh(signal) {
    const capturedInput = inputRef.current;
    const capturedPage = pageRef.current;
    const targetSelected = selectedRef.current;
    const { as_of: _asOf, source_stamp: _stamp, ...baseInput } = capturedInput;
    const nextInput = { ...baseInput, page: capturedPage };
    abortAllReads();
    setListState((old) => (old.loading ? { ...old, loading: false } : old));
    setDetailState((old) => (old.loading ? { ...old, loading: false } : old));
    const listGen = listGenRef.current,
      detailGen = detailGenRef.current;
    const isCurrentStage = () =>
      mountedRef.current &&
      listGenRef.current === listGen &&
      detailGenRef.current === detailGen &&
      !signal.aborted &&
      inputRef.current === capturedInput &&
      selectedRef.current === targetSelected;
    const nextList = await A.readView(nextInput, signal, targetSelected);
    if (!isCurrentStage()) return undefined;
    const committedInput = { ...baseInput, page: nextList.data.page.number };
    // 落到页面：换上新列表；所选建议仍在当前筛选里就同时换上同版读到的新详情，已离开就退选、收起详情。
    const land = (nextDetail) => {
      if (!isCurrentStage()) return false;
      cancelDownload();
      inputRef.current = committedInput;
      pageRef.current = nextList.data.page.number;
      listResultRef.current = nextList;
      staleRef.current = false;
      setInput(committedInput);
      setListState({ loading: false, result: nextList, error: null });
      if (nextDetail === null) {
        selectTemplate(null);
      } else {
        const syncedPaging = samplePagingFromDetail(nextDetail);
        samplePagingRef.current = syncedPaging;
        setSamplePaging(syncedPaging);
        setDetailState({ loading: false, result: nextDetail, error: null });
      }
      setError(null);
      setNotice('');
      setStaleError(null);
      return true;
    };
    if (targetSelected === null || !nextList.data.checked_suggestion.in_scope)
      return { inScope: false, commit: () => land(null) };
    const nextBound = {
      ...committedInput,
      as_of: nextList.meta.as_of,
      source_stamp: nextList.meta.source_stamp,
    };
    let nextDetail;
    try {
      nextDetail = await A.detail(targetSelected, nextBound, signal, {
        ...samplePagingRef.current,
        sample_ref: sampleRefRef.current,
      });
    } catch (detailErr) {
      if (isCurrentStage()) routeReadError(detailErr);
      throw detailErr;
    }
    if (!isCurrentStage()) return undefined;
    return { inScope: true, commit: () => land(nextDetail) };
  }
  React.useEffect(() => {
    mountedRef.current = true;
    loadWorkspace(initialInput, false);
    return () => {
      mountedRef.current = false;
      abortAllReads();
      if (downloadAbort.current) {
        downloadAbort.current.abort();
        downloadAbort.current = null;
      }
    };
  }, []);
  function reload() {
    cancelDownload();
    const { as_of: _asOf, source_stamp: _stamp, ...baseInput } = inputRef.current;
    const nextInput = { ...baseInput, page: pageRef.current };
    setError(null);
    setNotice('');
    loadWorkspace(nextInput, true);
  }
  function change(patch) {
    unlockSidebar();
    cancelDownload();
    const { as_of: _asOf, source_stamp: _stamp, ...baseInput } = inputRef.current;
    const nextInput = A.input({ ...baseInput, ...patch, page: 1 });
    selectedRef.current = null;
    setDetailFocus(false);
    setSelected(null);
    setSample(null);
    setError(null);
    setNotice('');
    loadWorkspace(nextInput, false);
  }
  function page(patch) {
    if (patch.size !== undefined) return change(patch);
    unlockSidebar();
    const { as_of: _asOf, source_stamp: _stamp, ...baseInput } = inputRef.current;
    const nextInput = { ...baseInput, ...patch };
    setNotice('');
    loadWorkspace(nextInput, false);
  }
  function pickTemplate(value, trigger = null) {
    unlockSidebar();
    if (value !== null) {
      openerRef.current = trigger;
      setDetailFocus(true);
    } else {
      setDetailFocus(false);
    }
    selectTemplate(value);
  }
  function pickSample(value) {
    unlockSidebar();
    sampleRefRef.current = value;
    setSample(value);
  }
  function resizeColumn(key, value) {
    unlockSidebar();
    setWidths((old) => ({ ...old, [key]: value }));
  }
  async function download() {
    if (downloading || !result || stale) return;
    if (downloadAbort.current) downloadAbort.current.abort();
    const controller = new AbortController();
    downloadAbort.current = controller;
    setDownloading(true);
    setNotice('');
    setError(null);
    try {
      const receipt = await A.download(result, bound, format, controller.signal);
      if (!controller.signal.aborted && downloadAbort.current === controller)
        setNotice('已导出 ' + receipt.rows + ' 项。');
    } catch (error) {
      if (!controller.signal.aborted && downloadAbort.current === controller) setError(routeReadError(error));
    } finally {
      if (downloadAbort.current === controller) {
        downloadAbort.current = null;
        setDownloading(false);
      }
    }
  }
  const disabled = listState.loading || downloading || stale;
  const detail = detailState.result && detailState.result.data;
  const loading = listState.loading || detailState.loading;
  const adoption = useAdoptionSession({ selected, detail, loading, stale, onStageRefresh: stageRefresh });
  const staleFeedback = React.useRef(null);
  const pageStale = adoption.open ? null : staleError;
  useFormErrorReveal({ error: pageStale, feedbackRef: staleFeedback });
  return (
    <section
      className="calib-workbench calibration-live"
      aria-label="工时定额校准"
      data-ready={!!data}
      data-source="production"
      data-stale={stale}
    >
      <header className="ca-heading">
        <div>
          <h2 className="wb-page-title">工时定额校准</h2>
          <p className="ca-muted wb-page-context">
            模板定额与实际加工记录
            {result ? ' · ' + WorkbenchTerms.data_as_of(WorkbenchFormat.dateTime(result.meta.as_of)) : ''}
          </p>
        </div>
        <div className="ca-actions">
          <Button
            icon="refresh-cw"
            aria-label="刷新校准数据"
            disabled={listState.loading || downloading}
            onClick={reload}
          />
          <Button
            icon="check"
            className="btn primary"
            reasonDisplay="tooltip"
            reason={adoption.openReason}
            onClick={adoption.openDialog}
            aria-expanded={adoption.open}
          >
            预检采用
          </Button>
          <Button
            icon="arrow-right"
            disabled={!data || disabled}
            onClick={() => onNavigate('review', { return_to: { view: 'calib', context: remembered } })}
          >
            执行复盘
          </Button>
        </div>
      </header>
      {adoption.notice && (
        <AdoptionNotice
          value={adoption.notice.receipt}
          leftScope={adoption.notice.leftScope}
          onDismiss={adoption.dismissNotice}
        />
      )}
      {adoption.open && (
        <div className="plana calibration-adoption" data-calibration-adoption="true">
          <AdoptionDialog session={adoption} detail={detail} loading={loading} stale={stale} />
        </div>
      )}
      <div className="ca-overview">
        <C.Filters
          value={input}
          queryDraft={queryDraft}
          onQueryDraftChange={setQueryDraft}
          onSearch={() => change({ query: queryDraft })}
          onClear={() => {
            setQueryDraft('');
            change({ query: '', source: null, status: 'all', deviation: 'all', column_filters: {} });
          }}
          onChange={change}
          disabled={disabled}
        />
        {input.part_ref && (
          <p className="ca-muted">
            已限定零件来源{' '}
            <Button icon="x" aria-label="清除零件限定" disabled={disabled} onClick={() => change({ part_ref: null })} />
          </p>
        )}
        {data && (
          <div className="ca-metrics" role="group" aria-label="校准概览">
            {[
              {
                key: 'total',
                label: '模板工序',
                active: input.status === 'all',
                onClick: () => change({ status: 'all' }),
              },
              {
                key: 'suggested',
                label: '已有建议',
                active: input.status === 'suggested',
                onClick: () => change({ status: input.status === 'suggested' ? 'all' : 'suggested' }),
              },
              {
                key: 'collecting',
                label: '积累中',
                active: input.status === 'collecting',
                onClick: () => change({ status: input.status === 'collecting' ? 'all' : 'collecting' }),
              },
              {
                key: 'insufficient_data',
                label: '数据不足',
                active: input.status === 'insufficient_data',
                onClick: () => change({ status: input.status === 'insufficient_data' ? 'all' : 'insufficient_data' }),
              },
              {
                key: 'over_20_percent',
                label: '绝对偏差 > 20%',
                active: input.deviation === 'over_20_percent',
                onClick: () => change({ deviation: input.deviation === 'over_20_percent' ? 'all' : 'over_20_percent' }),
              },
            ].map((card) => (
              <button
                type="button"
                className="ca-metric"
                key={card.key}
                data-metric={card.key}
                aria-pressed={card.active}
                disabled={disabled}
                onClick={card.onClick}
              >
                <span>{card.label}</span>
                <strong>{data.summary[card.key]}</strong>
              </button>
            ))}
          </div>
        )}
      </div>
      <ErrorBox error={listState.error || error} />
      <ErrorBox ref={staleFeedback} error={pageStale} />
      {(stale || listState.error) && (
        <Button icon="refresh-cw" disabled={downloading} onClick={reload}>
          刷新
        </Button>
      )}
      {notice && <p role="status">{notice}</p>}
      <div className={selected ? 'wb-detail-layout' : ''}>
        <div className="ca-list-pane" ref={listPaneRef}>
          <div className="ca-tools">
            <h3>校准明细{data ? '（' + data.page.total + ' 项）' : ''}</h3>
            <div className="ca-actions ca-actions-end">
              <label>
                格式
                <select
                  aria-label="导出格式"
                  value={format}
                  disabled={disabled || !data}
                  onChange={(event) => setFormat(event.target.value)}
                >
                  <option value="csv">CSV</option>
                  <option value="xlsx">XLSX</option>
                </select>
              </label>
              <Button
                transfer="export"
                busy={downloading}
                disabled={disabled || !data}
                reasonDisplay="tooltip"
                reason={data ? A.exportReason(data, format) : ''}
                onClick={download}
              >
                导出全部筛选
              </Button>
            </div>
          </div>
          {listState.loading && <EmptyState kind="loading" title="正在读取校准记录" />}
          <C.Table
            rows={data ? data.items : []}
            selected={selected}
            disabled={disabled}
            headerDisabled={downloading || stale}
            onPart={setPart}
            onSelect={pickTemplate}
            scope={bound}
            widths={widths}
            total={data ? data.page.total : undefined}
            onResize={resizeColumn}
            onSort={(sort, direction) => change({ sort: direction ? sort : 'part_no', direction: direction || 'asc' })}
            onFilter={(key, rule) => {
              const filters = { ...input.column_filters };
              if (rule === null) delete filters[key];
              else filters[key] = rule;
              change({ column_filters: filters });
            }}
          />
          <C.Page
            page={data ? data.page : { number: currentPage, size: input.size }}
            onChange={page}
            disabled={disabled || !data}
          />
        </div>
        {selected && (
          <CalibrationDetail
            result={detailState.result}
            busy={loading}
            error={detailState.error}
            stale={stale}
            selected={selected}
            bound={bound}
            sampleRef={sampleRef}
            onSample={pickSample}
            onSamplePage={pageSamples}
            routeReadError={routeReadError}
            onClose={() => pickTemplate(null)}
            onRefresh={reload}
            triggerRef={openerRef}
            autoFocus={detailFocus}
            onFocused={() => setDetailFocus(false)}
          />
        )}
      </div>
      {part && (
        <ProcessDetailView
          partRef={part.part_ref}
          initialStage="hours"
          templateOperationRef={part.template_operation_ref}
          onClose={() => setPart(null)}
        />
      )}
    </section>
  );
}

function CalibrationWorkspace(props) {
  WorkbenchCaption.useCaption(null);
  let initialInput;
  try {
    initialInput = CalibrationAPI.initial(props.initialContext);
  } catch (error) {
    return (
      <section className="calibration-live">
        <h2 className="wb-page-title">工时定额校准</h2>
        <CalibrationControls.ErrorBox error={error} />
      </section>
    );
  }
  return <Workspace key={JSON.stringify(props.initialContext)} {...props} initialInput={initialInput} />;
}

export { CalibrationWorkspace, Workspace };
export default CalibrationWorkspace;
