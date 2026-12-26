import APSProcessAPI from './ProcessAPI.js';
import P from './ProcessContract.js';
import ProcessOpTypeCreate from './ProcessOpTypeCreate.jsx';
import E from './ProcessStageEditor.jsx';
import {
  Button,
  CommandAction,
  ErrorBox,
  FieldCell,
  Icon,
  Issues,
  Modal,
  useFormErrorReveal,
  useRevealSignal,
} from './ResourceControls.jsx';
import { Pager as ResourceTablePager } from './ResourceTables.jsx';
import APSResourceAPI from './resource-api.js';
import C from './resource-contract.js';
import { failure, reconcileNotice } from './shared/contract/kit.js';
import React, { createPortal } from './shared/runtime/react.js';
import { rejectSent } from './shared/session/command-session.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { useQuery } from './shared/session/query.js';

// 草稿记下工种类别，换归属时据此判断已选工种是否还相容。
function buildFromActive(activeRows) {
  return Object.fromEntries(
    activeRows.map((row) => [
      row.ref,
      {
        ref: row.ref,
        source: row.source,
        op_type_ref: row.op_type_ref,
        op_type_label: row.op_type_label,
        op_type_category: row.op_type_category,
        supplier_ref: row.supplier_ref,
        supplier_label: row.supplier_label,
      },
    ]),
  );
}
function build(entity) {
  return buildFromActive(E.active(entity));
}
const sameOperationSource = (a, b) =>
  a.source === b.source && a.op_type_ref === b.op_type_ref && a.supplier_ref === b.supplier_ref;
function sameSourceDraft(a, b) {
  const aKeys = Object.keys(a),
    bKeys = Object.keys(b);
  if (aKeys.length !== bKeys.length) return false;
  return aKeys.every((ref) => C.own(b, ref) && sameOperationSource(a[ref], b[ref]));
}
function reconcile(draft, _before, after, original) {
  const activeAfter = E.active(after),
    freshMap = buildFromActive(activeAfter),
    next = { ...freshMap },
    conflicts = [];
  activeAfter.forEach((row) => {
    const current = draft[row.ref],
      previous = original[row.ref],
      fresh = freshMap[row.ref];
    if (!current || !previous) return;
    const localChanged = !sameOperationSource(current, previous);
    const remoteChanged = !sameOperationSource(fresh, previous);
    if (localChanged && !remoteChanged) {
      next[row.ref] = {
        ...fresh,
        source: current.source,
        op_type_ref: current.op_type_ref,
        op_type_label: current.op_type_label,
        op_type_category: current.op_type_category,
        supplier_ref: current.supplier_ref,
        supplier_label: current.supplier_label,
      };
    } else if (localChanged && remoteChanged && !sameOperationSource(current, fresh)) {
      conflicts.push('工序 ' + row.sequence + ' 归属、工种与供应商');
    }
  });
  // 合并后的草稿仍保留的合并段要由同一家承接全部成员，承接方不一致就整段退回最新资料。
  keptGroups(activeAfter, after.external_groups, next).forEach(({ group, members }) => {
    const suppliers = new Set(members.map((row) => next[row.ref].supplier_ref));
    if (suppliers.size > 1) {
      members.forEach((row) => {
        next[row.ref] = freshMap[row.ref];
      });
      conflicts.push('外协组 ' + group.start_sequence + ' 至 ' + group.end_sequence + ' 供应商与工种');
    }
  });
  return { draft: next, baseline: freshMap, notice: reconcileNotice({ conflicts }) };
}
// 这次保存后仍保留的合并外协段（键为段编号）：与后端 stage_apply.source_group_changes 同一判据——段内有效成员只要有一道
// 在草稿里不是外协或改绑了其他工种，这一段就解除。只有合并段要整段同一家承接；逐序段的成员本来就各选各的供应商。
function keptGroups(active, groups, draft) {
  const kept = new Map();
  groups.forEach((group) => {
    if (group.merge_mode !== 'merged') return;
    const members = active.filter((row) => row.external_group_ref === group.ref);
    if (
      members.length &&
      members.every((row) => draft[row.ref].source === 'external' && draft[row.ref].op_type_ref === row.op_type_ref)
    )
      kept.set(group.ref, { group, members });
  });
  return kept;
}
// 零件详情的 supplier_candidates 按工种列出同一快照里可承接它的可用供应商，只列有可用供应商的工种。
const candidateRefs = (candidates, opTypeRef) => (C.own(candidates, opTypeRef) ? candidates[opTypeRef] : []);
// 一次选商：members 是这次一起选供应商的工序（带草稿的工种），group 是整段选商的段范围，逐序选商为 null。
// 有成员没选工种就要先补那一序；否则可采用的是每个成员工种都能承接的可用供应商（shared，各成员候选的交集）。
function supplierChoice(members, candidates, group) {
  const missing = members.filter((item) => item.op_type_ref === null);
  return {
    group,
    members,
    candidates,
    missingReason: missing.length
      ? '请先为工序 ' + missing.map((item) => item.sequence).join('、') + ' 选择外协工种。'
      : '',
    shared: missing.length
      ? []
      : members
          .map((item) => candidateRefs(candidates, item.op_type_ref))
          .reduce((shared, refs) => shared.filter((ref) => refs.includes(ref))),
  };
}
// 某家供应商能否采用只看这次选商：缺工种的成员先补工种；否则这家要能承接每个成员的工种。
function supplierReason(row, choice) {
  if (row.status !== 'active') return '供应商未启用，不能选择。';
  if (choice.missingReason) return choice.missingReason;
  const unsupported = choice.members.filter(
    (item) => !candidateRefs(choice.candidates, item.op_type_ref).includes(row.ref),
  );
  return unsupported.length
    ? '不能承接：' + unsupported.map((item) => '工序 ' + item.sequence + ' ' + item.op_type_label).join('、') + '。'
    : '';
}
// 这次给哪些工序选供应商：保留的合并段整段一起选，其余外协工序各选各的；按工序编号给出各自的选商（supplierChoice）。
// 行内提示、待选计数、选择窗、选择与清除、保存前的错误定位都取这一份。
function supplierChoices(active, kept, draft, candidates) {
  const choices = new Map(),
    withDraft = (row) => ({ ...row, ...draft[row.ref] });
  kept.forEach(({ group, members }) => {
    const choice = supplierChoice(members.map(withDraft), candidates, group);
    members.forEach((row) => {
      choices.set(row.ref, choice);
    });
  });
  active.forEach((row) => {
    if (draft[row.ref].source === 'external' && !choices.has(row.ref))
      choices.set(row.ref, supplierChoice([withDraft(row)], candidates, null));
  });
  return choices;
}
// 草稿工序还在等选什么，与后端 SupplierAvailability.pending 同一口径；外协工序按它这次的选商数可承接的可用供应商，
// 等同段别的序补工种时不另计，原因只记在缺工种的那一序。
function draftPending(row, choice) {
  if (row.op_type_ref === null) return { code: 'op_type_required', candidate_count: null };
  if (row.source === null) return { code: 'source_choice_required', candidate_count: null };
  if (row.source === 'internal' || row.supplier_ref !== null || choice.missingReason) return null;
  const count = choice.shared.length;
  return { code: count ? 'supplier_choice_required' : 'no_supplier_available', candidate_count: count };
}
// 归属页负责的工序项；后端的供应商拒绝报 operations.<工序编号>.supplier_ref，保存前的本地检查报第一道还在待选的工序等的那一项。
const rowKeys = ['source', 'op_type_ref', 'supplier_ref'];
const pendingKeys = {
  op_type_required: 'op_type_ref',
  supplier_choice_required: 'supplier_ref',
  no_supplier_available: 'supplier_ref',
};
function input(active, draft, pendings) {
  const blocked = active.find((row) => pendings.get(row.ref) !== null);
  if (blocked) {
    const key = draft[blocked.ref].source === null ? 'source' : pendingKeys[pendings.get(blocked.ref).code];
    throw failure('工序 ' + blocked.sequence + ' 请补齐归属、工种和外协供应商。', {
      fields: [
        {
          path: 'operations.' + blocked.ref + '.' + key,
          message: '工序 ' + blocked.sequence + ' 资料未填完整。',
        },
      ],
    });
  }
  if (!active.length) throw failure('尚无有效工序，不能保存归属。');
  return {
    operations: active.map((row) => {
      const current = draft[row.ref];
      return {
        ref: row.ref,
        source: current.source,
        op_type_ref: current.op_type_ref,
        supplier_ref: current.source === 'internal' ? null : current.supplier_ref,
      };
    }),
    discard_group_refs: [],
  };
}
// target 是这次要选的：选工种为 { kind: 'op_type', sequence, source }，选供应商为 { kind: 'supplier', sequence, choice }，
// 每家能否采用只看 choice（supplierChoice）。
function ProcessSourcePicker({ target, onSelect, onClose, disabled }) {
  const [search, setSearch] = React.useState(''),
    [scope, setScope] = React.useState({ query: '', page: 1, size: 50 });
  const read = useQuery(
    (signal) =>
      APSResourceAPI.forNamespace('resources').list(
        target.kind,
        { ...scope, ...(target.kind === 'op_type' ? { category: target.source } : {}) },
        signal,
      ),
    [target.kind, target.source, scope],
  );
  const data = read.result && read.result.data,
    title = target.kind === 'op_type' ? P.sourceLabel(target.source) + '工种' : '供应商';
  const reasonsByRef = React.useMemo(() => {
    if (!data || target.kind !== 'supplier') return null;
    return new Map(data.entities.map((row) => [row.ref, supplierReason(row, target.choice)]));
  }, [data, target]);
  const grouped = target.kind === 'supplier' && target.choice.group;
  const subject = grouped
    ? '外协组 ' + grouped.start_sequence + ' 至 ' + grouped.end_sequence
    : '工序 ' + target.sequence;
  return (
    <Modal
      title={'选择' + title + ' · ' + subject}
      icon="search"
      onClose={onClose}
      locked={disabled}
      footer={
        <Button onClick={onClose} disabled={disabled}>
          取消
        </Button>
      }
    >
      <div className="modal-b scroll">
        {target.kind === 'supplier' && (
          <p>
            {grouped ? '本次选择会统一用于本组全部工序：' : '请选择能承接本工序的供应商：'}
            {target.choice.members.map((row) => row.sequence + ' ' + (row.op_type_label || '未选工种')).join('、')}
            。只有能承接全部所列工种的启用供应商可以采用。
          </p>
        )}
        <form
          className="toolbar"
          onSubmit={(event) => {
            event.preventDefault();
            setScope({ query: search, page: 1, size: 50 });
          }}
        >
          <label className="search">
            <Icon name="search" />
            <input
              type="search"
              aria-label={'搜索' + title}
              value={search}
              onChange={(event) => setSearch(event.target.value)}
              disabled={disabled}
            />
          </label>
          <Button type="submit" icon="search" disabled={disabled}>
            搜索
          </Button>
        </form>
        <ErrorBox error={read.error} />
        {read.error && (
          <Button icon="refresh-cw" onClick={() => setScope({ query: search, page: 1, size: 50 })}>
            刷新选项
          </Button>
        )}
        {read.loading && <p role="status">正在读取选项…</p>}
        {data && (
          <>
            <Issues issues={read.result.warnings} />
            <div className="wb-table-frame">
              <table
                className="tbl wb-table"
                aria-label={title + '选项'}
                style={{ width: '100%', tableLayout: 'fixed' }}
              >
                <caption className="wb-visually-hidden">{title + '选项'}</caption>
                <thead>
                  <tr>
                    <th scope="col">编号</th>
                    <th scope="col">名称</th>
                    {target.kind === 'supplier' && <th scope="col">承接工种</th>}
                    <th scope="col">选择</th>
                  </tr>
                </thead>
                <tbody>
                  {data.entities.map((row) => {
                    const reason = reasonsByRef ? reasonsByRef.get(row.ref) : '';
                    return (
                      <tr key={row.ref}>
                        <td>{row.business_code}</td>
                        <td>{row.label}</td>
                        {target.kind === 'supplier' && (
                          <td>{row.relationships.op_types.map((item) => item.label).join('、') || '未登记承接工种'}</td>
                        )}
                        <td>
                          <Button
                            icon="check"
                            reason={reason}
                            disabled={
                              disabled ||
                              !(row.status === 'active' || (target.kind === 'op_type' && row.status === null)) ||
                              (target.kind === 'op_type' && !P.supportsSource(row.fields.category, target.source))
                            }
                            aria-label={'采用 ' + row.label}
                            onClick={() => onSelect(row)}
                          >
                            采用
                          </Button>
                        </td>
                      </tr>
                    );
                  })}
                  {!data.entities.length && (
                    <tr>
                      <td colSpan={target.kind === 'supplier' ? 4 : 3}>没有匹配选项。</td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
            <ResourceTablePager
              page={data.page}
              disabled={disabled || read.loading}
              onPage={(page) =>
                setScope((current) => ({ ...current, page, snapshot_ref: read.result.meta.snapshot_ref }))
              }
              onSize={(size) => setScope((current) => ({ ...current, size, page: 1, snapshot_ref: undefined }))}
            />
          </>
        )}
      </div>
    </Modal>
  );
}
function ProcessSourceEditor({
  basis,
  command,
  guardOwner,
  active: isActive = true,
  disabled,
  subjectRetired,
  onDirty,
  onOverlay,
  onResourceCommitted,
  onReloadPart,
  reloadingPart,
}) {
  const model = E.useDraft({
    basis,
    command,
    token: E.snapshotOf,
    stage: 'source',
    build,
    reconcile,
    onDirty,
    sameDraft: sameSourceDraft,
    reloadingPart,
    subjectRetired,
  });
  const retired = model.retired;
  const entity = model.base.data,
    draft = model.draft,
    rows = entity.operations,
    paging = E.usePage(rows);
  const groups = React.useMemo(() => P.groupIndex(entity.external_groups), [entity.external_groups]);
  const [picker, setPicker] = React.useState(null),
    [create, setCreate] = React.useState(null);
  const [discarded, setDiscarded] = React.useState([]);
  const sectionRef = React.useRef(null),
    stageErrorRef = React.useRef(null),
    locateRef = React.useRef(null),
    locate = useRevealSignal();
  // 保存送出的是这份预检签出的写票；确认被拒或重检被服务端明确拒绝即撤下（规则见 preview-session.js）。
  const previewSession = usePublishedPreview({
    intent: command,
    guardOwner,
    getSubject: () => entity.ref,
    tokenOf: (value) => value.response.data.write_context.write_token,
  });
  const checking = previewSession.loading;
  const preflightResult = previewSession.value;
  const preview =
    !retired &&
    !model.loadFailed &&
    !model.stale &&
    preflightResult &&
    preflightResult.base === model.base &&
    preflightResult.draft === draft
      ? preflightResult
      : null;
  const blocked = disabled || command.busy || command.refreshing || command.phase === 'done';
  const stageReason = E.reason(model, 'source'),
    editBlocked = blocked || retired || Boolean(command.unconfirmed) || entity.workflow.route.state !== 'confirmed';
  function invalidate() {
    previewSession.clear();
    setDiscarded([]);
  }
  React.useEffect(() => {
    if (!command.unconfirmed) invalidate();
  }, [model.draft, model.base, model.review, disabled]);
  // The parent overlay follows the open dialogs, including a remount or unmount while one is open.
  React.useEffect(() => {
    onOverlay(!!picker || !!create);
    return () => onOverlay(false);
  }, [!!picker, !!create, onOverlay]);
  async function reloadLatest() {
    if (blocked || retired || checking || model.busy) return;
    let staged = null;
    await previewSession.run(
      async (signal) => {
        staged = await onReloadPart(signal);
        if (!staged) return undefined;
        return null;
      },
      {
        canCommit: () => staged.commit(),
        onCommit: () => {
          if (model.commitReload(staged.fresh)) command.clearRejection({ includeStale: true });
          setDiscarded([]);
        },
        onError: (problem) => {
          model.setError(problem);
        },
      },
    );
  }
  function acceptLatest() {
    if (retired) return;
    if (model.accept()) command.clearRejection({ includeStale: true });
  }
  // 改了草稿：旧预检作废，被拒的提交和它的标红一起清掉。
  function edit(next) {
    invalidate();
    model.edit(next);
    command.clearRejection();
  }
  function change(ref, patch) {
    edit((current) => ({ ...current, [ref]: { ...current[ref], ...patch } }));
  }
  function openPicker(row, kind) {
    if (editBlocked) return;
    invalidate();
    setPicker(
      kind === 'supplier'
        ? { kind, sequence: row.sequence, choice: choices.get(row.ref) }
        : { kind, ref: row.ref, sequence: row.sequence, source: draft[row.ref].source },
    );
  }
  function closePicker() {
    setPicker(null);
  }
  function choose(row) {
    edit((current) => {
      const next = { ...current };
      if (picker.kind === 'supplier')
        picker.choice.members.forEach((item) => {
          next[item.ref] = { ...next[item.ref], supplier_ref: row.ref, supplier_label: row.label };
        });
      else {
        // 外协工序改绑了工种：原外协组会解除，只清本工序原供应商，不动同组未改工种的其他成员。
        const changedOpType = picker.source === 'external' && current[picker.ref].op_type_ref !== row.ref;
        next[picker.ref] = {
          ...next[picker.ref],
          op_type_ref: row.ref,
          op_type_label: row.label,
          op_type_category: row.fields.category,
          ...(changedOpType ? { supplier_ref: null, supplier_label: null } : {}),
        };
      }
      return next;
    });
    closePicker();
  }
  function clearSupplier(row) {
    edit((current) => {
      const next = { ...current };
      choices.get(row.ref).members.forEach((item) => {
        next[item.ref] = { ...next[item.ref], supplier_ref: null, supplier_label: null };
      });
      return next;
    });
  }
  async function preflight() {
    if (blocked || retired || stageReason || checking) return;
    let body;
    try {
      body = input(active, draft, pendings);
    } catch (problem) {
      model.setError(problem);
      return;
    }
    const baseSnap = model.base,
      draftSnap = draft;
    const outcome = await previewSession.run(
      async (signal) => {
        // 本页的错误归这次读取；上一笔确认的反馈留到新预检发布时才结束。
        model.setError(null);
        const response = await APSProcessAPI.stagePreview(
          entity.ref,
          'source_confirm',
          body,
          baseSnap.meta.snapshot_ref,
          signal,
        );
        return { response, body, base: baseSnap, draft: draftSnap };
      },
      {
        onCommit: () => {
          setDiscarded([]);
        },
        onError: (problem) => {
          rejectSent(command.ledger, baseSnap.meta.snapshot_ref, problem);
          model.setError(problem);
        },
      },
    );
    // 要解除旧段或会新增外协段时先停在预检，交代保存结果后由用户再点保存。
    if (
      outcome.status === 'committed' &&
      !outcome.value.response.data.affected_groups.length &&
      !outcome.value.response.data.created_groups.length
    ) {
      await command.submit(
        'process',
        'source_confirm',
        entity.ref,
        outcome.value.response.data.write_context,
        outcome.value.body,
      );
    }
  }
  const affected = preview ? preview.response.data.affected_groups : [],
    acknowledgement = affected.every((row) => discarded.includes(row.ref));
  const created = preview ? preview.response.data.created_groups : [];
  const displayGroups = Array.from(
    new Map(entity.external_groups.concat(affected).map((row) => [row.ref, row])).values(),
  );
  const saveReason = stageReason || (preview && (!acknowledgement ? '请确认解除上方受影响的外协组。' : ''));
  async function save() {
    if (command.unconfirmed || blocked || retired || checking || saveReason) return;
    if (!preview) {
      await preflight();
      return;
    }
    await command.submit('process', 'source_confirm', entity.ref, preview.response.data.write_context, {
      ...preview.body,
      discard_group_refs: discarded,
    });
  }
  const feedbackModel = { ...model, reload: reloadLatest, accept: acceptLatest };
  const active = React.useMemo(() => E.active(entity), [entity]);
  // 这次保存后仍保留的合并段与各外协工序这次的选商，随草稿即时更新。
  const kept = React.useMemo(
    () => keptGroups(active, entity.external_groups, draft),
    [active, entity.external_groups, draft],
  );
  const choices = React.useMemo(
    () => supplierChoices(active, kept, draft, entity.supplier_candidates),
    [active, kept, draft, entity.supplier_candidates],
  );
  // 每道有效工序在当前草稿上的待选原因：随草稿的最终工种、归属与供应商即时更新。
  const pendings = React.useMemo(
    () => new Map(active.map((row) => [row.ref, draftPending(draft[row.ref], choices.get(row.ref))])),
    [active, draft, choices],
  );
  const pendingItems = P.pendingCountItems(P.pendingCounts(Array.from(pendings.values())));
  // 本页检查的错误优先；否则是这道工艺上次提交被拒的错误。
  const shownError = model.error || command.error;
  const errorTarget = E.errorPage(shownError, entity.operations, paging.page.size, rowKeys);
  const editorActive = isActive && !picker && !create;
  useFormErrorReveal({ error: model.error, scopeRef: sectionRef, feedbackRef: stageErrorRef, active: editorActive });
  useFormErrorReveal({
    error: command.error,
    scopeRef: sectionRef,
    feedbackRef: locateRef,
    active: editorActive && C.fieldErrors(command.error).length > 0,
  });
  useFormErrorReveal({ error: locate.signal, scopeRef: sectionRef, feedbackRef: stageErrorRef, active: editorActive });
  return (
    <section data-process-source-editor ref={sectionRef}>
      {pendingItems.length > 0 && (
        <div className="match-note is-block" role="status" data-process-pending-choices>
          还有工序留空待选：{pendingItems.map((item) => item.text).join('、')}。请逐行补选后保存。
        </div>
      )}
      {active.some(
        (row) =>
          draft[row.ref] &&
          (row.op_type_ref !== draft[row.ref].op_type_ref ||
            (row.source !== null && row.source !== draft[row.ref].source)),
      ) && (
        <p role="status">
          更换实际工种或切换自制/外协归属后，将清除原换型工时、单件工时和本序外协周期，请重新填写并保存。
        </p>
      )}
      <div className="toolbar">
        <E.Search paging={paging} disabled={blocked} />
        <span>共 {active.length} 道有效工序</span>
        <span className="tb-spacer" />
        <Button
          icon="plus"
          disabled={editBlocked}
          onClick={() => {
            invalidate();
            setCreate({});
          }}
        >
          新增工种
        </Button>
      </div>
      <div className="wb-table-frame">
        <table
          className="tbl wb-table wb-table--editable"
          aria-label="归属明细"
          style={{ minWidth: 950, tableLayout: 'fixed' }}
        >
          <caption className="wb-visually-hidden">{'归属明细'}</caption>
          <thead>
            <tr>
              <th scope="col" style={{ width: 150 }}>
                工序
              </th>
              <th scope="col" style={{ width: 160 }}>
                工种
              </th>
              <th scope="col" style={{ width: 170 }}>
                归属
              </th>
              <th scope="col" style={{ width: 210 }}>
                供应商
              </th>
              <th scope="col">资料状态 / 问题</th>
            </tr>
          </thead>
          <tbody>
            {paging.rows.map((row) => {
              if (row.status !== 'active') return <E.HistoryRow key={row.ref} row={row} hours={false} />;
              // segment 是本序所在、这次保存后仍保留的合并段：整段周期与整段选商只对它成立。
              const current = draft[row.ref],
                choice = choices.get(row.ref),
                segment = kept.get(row.external_group_ref),
                cycle = segment && P.groupCycle(row, groups);
              const at = (key) => 'operations.' + row.ref + '.' + key;
              const pending = pendings.get(row.ref);
              const supplierPending = P.pendingAt(pending, 'supplier');
              const supplierWait =
                !supplierPending &&
                current.source === 'external' &&
                current.supplier_ref === null &&
                choice.missingReason;
              // 换归属只清掉与新归属不相容的工种；供应商只属于外协，换归属一律清掉。
              const switchSource = (source) =>
                change(
                  row.ref,
                  P.supportsSource(current.op_type_category, source)
                    ? { source, supplier_ref: null, supplier_label: null }
                    : {
                        source,
                        op_type_ref: null,
                        op_type_label: null,
                        op_type_category: null,
                        supplier_ref: null,
                        supplier_label: null,
                      },
                );
              // 已保存的章单独显示；已保存记录的问题只在本行草稿未改时显示，改过的行以草稿的待选提示为准。
              return (
                <tr
                  key={row.ref}
                  data-process-location={row.ref}
                  data-process-pending-choice={pending === null ? undefined : pending.code}
                >
                  <td>
                    <b>{row.sequence}</b> {row.label}
                    {cycle && (
                      <div className="muted" data-process-cycle-group={row.external_group_ref}>
                        {cycle}
                      </div>
                    )}
                  </td>
                  <td>
                    <span>{current.op_type_label || '未选工种'}</span>
                    {P.pendingAt(pending, 'op_type') && (
                      <div>
                        <E.Pending pending={pending} sourceFirst={current.source === null} />
                      </div>
                    )}
                    <div>
                      <FieldCell path={at('op_type_ref')} error={shownError}>
                        <Button
                          icon="search"
                          aria-label={'选择工序 ' + row.sequence + ' 工种'}
                          disabled={editBlocked || !current.source}
                          onClick={() => openPicker(row, 'op_type')}
                        />
                      </FieldCell>
                    </div>
                  </td>
                  <td>
                    <FieldCell path={at('source')} error={shownError}>
                      <span className="segm" role="group" aria-label={'工序 ' + row.sequence + ' 归属'}>
                        {['internal', 'external'].map((source) => (
                          <Button
                            key={source}
                            className={current.source === source ? 'on ' + (source === 'internal' ? 'int' : 'ext') : ''}
                            aria-pressed={current.source === source}
                            disabled={editBlocked}
                            onClick={() => {
                              if (source !== current.source) switchSource(source);
                            }}
                          >
                            {P.sourceLabel(source)}
                          </Button>
                        ))}
                      </span>
                    </FieldCell>
                    {P.pendingAt(pending, 'source') && (
                      <div>
                        <E.Pending pending={pending} />
                      </div>
                    )}
                  </td>
                  <td>
                    {current.source === 'internal' ? (
                      '不适用'
                    ) : (
                      <>
                        <span data-process-supplier-wait={supplierWait ? true : undefined}>
                          {supplierPending ? (
                            <E.Pending pending={pending} />
                          ) : (
                            supplierWait || current.supplier_label || '未选供应商'
                          )}
                        </span>
                        <div>
                          <FieldCell path={at('supplier_ref')} error={shownError}>
                            <Button
                              icon="search"
                              aria-label={'选择工序 ' + row.sequence + ' 供应商'}
                              disabled={editBlocked || current.source !== 'external'}
                              onClick={() => openPicker(row, 'supplier')}
                            />
                          </FieldCell>
                          {current.supplier_ref && (
                            <Button
                              icon="x"
                              aria-label={'清除工序 ' + row.sequence + ' 供应商'}
                              title={segment ? '清除本外协组所有工序的供应商' : '清除供应商'}
                              disabled={editBlocked}
                              onClick={() => clearSupplier(row)}
                            />
                          )}
                        </div>
                        {segment && <div className="muted">选择或清除供应商会应用到本外协组。</div>}
                      </>
                    )}
                  </td>
                  <td>
                    <div className="muted">
                      <E.Confirmation record={row.confirmation.source} />
                    </div>
                    {sameOperationSource(current, row) && <Issues issues={row.issues} />}
                  </td>
                </tr>
              );
            })}
            {!paging.rows.length && (
              <tr>
                <td colSpan={5}>{rows.length ? '没有匹配的工序。' : '尚无工序记录。'}</td>
              </tr>
            )}
          </tbody>
        </table>
      </div>
      <E.Pager paging={paging} disabled={blocked} />
      <E.Groups
        rows={displayGroups}
        affected={affected.map((row) => row.ref)}
        discarded={discarded}
        onDiscard={preview ? setDiscarded : undefined}
        disabled={editBlocked || checking}
      />
      {kept.size > 0 && <p className="muted">需要让组内工序改用不同供应商时，请先到工时定额页管理、拆分外协组。</p>}
      {preview && (affected.length > 0 || created.length > 0) && <Issues issues={preview.response.warnings} />}
      {affected.length > 0 && (
        <p role="status">本次修改将解除 {affected.length} 个外协组，请在上方外协组列表中确认变化。</p>
      )}
      {created.map((group, index) => (
        <p key={index} role="status" data-process-created-group>
          {P.createdGroupText(group)}
        </p>
      ))}
      {created.length > 0 && <p role="status">请核对后再点「保存归属」。</p>}
      <E.Feedback
        model={feedbackModel}
        disabled={blocked || checking}
        paging={paging}
        target={errorTarget}
        locate={locate}
        errorRef={stageErrorRef}
        locateRef={locateRef}
      />
      <div className="pd-foot sticky">
        <span className="muted">保存全部 {active.length} 道有效工序（含其他页及筛选隐藏工序）。</span>
        <CommandAction
          pending={isActive && command.unconfirmed}
          busy={command.busy}
          locked={blocked || checking}
          onReplay={command.replay}
        >
          <Button
            icon="check"
            className="btn primary"
            busy={checking}
            disabled={blocked || retired}
            reason={saveReason}
            onClick={save}
          >
            保存归属
          </Button>
        </CommandAction>
      </div>
      {picker &&
        createPortal(
          <div className="plana process-detail">
            <ProcessSourcePicker target={picker} onSelect={choose} onClose={closePicker} disabled={blocked} />
          </div>,
          document.body,
        )}
      {create &&
        createPortal(
          <div className="plana process-detail">
            <ProcessOpTypeCreate
              onClose={() => setCreate(null)}
              onCommitted={(receipt) => {
                void reloadLatest();
                onResourceCommitted(receipt);
              }}
            />
          </div>,
          document.body,
        )}
    </section>
  );
}

export { ProcessSourceEditor, ProcessSourcePicker, supplierChoice };
export default ProcessSourceEditor;
