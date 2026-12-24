import React from './shared/runtime/react.js';
import B from './BatchContract.js';
import { Button, Field } from './ResourceControls.jsx';
import { display, rawDateEntries } from './BatchControls.jsx';
import WorkbenchTerms from './WorkbenchTerms.js';
import WorkbenchFormat from './WorkbenchFormat.js';
import { WorkbenchReference } from './WorkbenchReferences.jsx';
import { failure, parseDecimalText } from './shared/contract/kit.js';

// 批次各预检窗的正文：批量修改、删除、复制的前后对照，批量生成工序的分组，拆批与撤销拆批的数量和物料。窗框与确认在 BatchForms.Preview。
const ENTERED_HOURS = { exact: true },
  ENTERED_DAYS = { exact: true };
// 拆批、撤销拆批的物料份额是后端实际写入的值（十进制整份），页面按批次详情的口径原样显示，不在前端相加或凑整：
// 已有到料与分次到料像物料编辑那样分开列出，分次到料逐笔写日期。
const supply = (initial, arrivals) =>
  '当前已到料 ' +
  B.amount(initial) +
  (arrivals.length
    ? '；分批到料 ' + arrivals.map((item) => item.arrival_date + ' ' + B.amount(item.quantity)).join('、')
    : '');
const count = (value) => WorkbenchFormat.number(value, { digits: 0 });

function BulkValue({ row }) {
  if (!row) return '删除';
  const rawEntries = rawDateEntries(row.fields);
  // 齐套按详情、列表同一个有效齐套显示；其余字段显示维护值。
  return (
    <>
      <div>
        {[
          row.business_code,
          row.relationships.part_no,
          ...B.fields.map((key) =>
            key === 'ready_status' ? B.readyLabel(row.display_ready_status) : display(key, row.fields[key]),
          ),
        ].join(' · ')}
      </div>
      {rawEntries && <WorkbenchReference label="原值" entries={rawEntries} />}
      {row.operations.map((op, index) => (
        <div key={index}>
          {op.business_code} · {op.sequence} · {op.label} · {WorkbenchTerms.operation_sources[op.source]} ·
          {Object.values(op.resources)
            .filter(Boolean)
            .map((resource) => WorkbenchFormat.resourceLabel(resource.business_code, resource.label))
            .join(' / ')}{' '}
          ·{' '}
          {op.source === 'internal' ? (
            <>
              换型 {WorkbenchFormat.hours(op.setup_hours, ENTERED_HOURS)} / 单件{' '}
              {WorkbenchFormat.hours(op.unit_hours, ENTERED_HOURS)}
            </>
          ) : (
            <>
              {op.external_group && op.external_group.merge_mode === 'merged'
                ? '整组周期 ' + WorkbenchFormat.number(op.external_group.total_days, ENTERED_DAYS)
                : '本序周期 ' + WorkbenchFormat.number(op.external_days, ENTERED_DAYS)}{' '}
              天
            </>
          )}{' '}
          · {WorkbenchTerms.execution_states[op.execution_state]}
        </div>
      ))}
      <div>物料需求 {row.relationships.material_requirement_count} 项</div>
    </>
  );
}
function BulkRows({ preview }) {
  return (
    <div className="batch-preview wb-table-frame" data-sticky-head>
      <table className="tbl wb-table">
        <caption className="wb-visually-hidden">批次变更前后对照</caption>
        <thead>
          <tr>
            <th scope="col">原记录</th>
            <th scope="col">确认后</th>
          </tr>
        </thead>
        <tbody>
          {preview.rows.map((row) => (
            <tr key={row.entity_ref}>
              <td>
                <BulkValue row={row.before} />
              </td>
              <td>
                <BulkValue row={row.after} />
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
// 批量生成工序：三组计数与逐批结果；第一组为空时后端不签写票，这份预检只供查看。
function GenerationRows({ preview }) {
  const groups = WorkbenchTerms.generation_groups;
  return (
    <>
      <div className="batch-sync-summary">
        {Object.keys(groups).map((key) => (
          <span key={key}>
            {groups[key]} <b>{count(preview.groups[key])}</b> 批
          </span>
        ))}
      </div>
      {preview.groups.generate === 0 && (
        <p role="status">所选批次都已有工序或零件工艺未齐，本次没有可生成工序的批次。</p>
      )}
      <div className="batch-preview wb-table-frame" data-sticky-head>
        <table className="tbl wb-table">
          <caption className="wb-visually-hidden">批量生成工序明细</caption>
          <thead>
            <tr>
              <th scope="col">批次</th>
              <th scope="col">结果</th>
              <th scope="col">说明</th>
            </tr>
          </thead>
          <tbody>
            {preview.rows.map((row) => (
              <tr key={row.entity_ref}>
                <td>{row.business_code}</td>
                <td>{groups[row.group]}</td>
                <td>{row.reason === null ? '按零件工艺生成工序' : row.reason}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </>
  );
}
// 有物料需求时，数量留空按最多可拆数量预检（截至所选日到料可开工的件数里，原批至少留 1 件）；没有物料需求时必须填写。详情拆批窗与运行页拆批面板用同一句。
const SPLIT_BLANK = '有物料需求时，数量留空按最多可拆数量预检；没有物料需求时必须填写';
const INVALID_QUANTITY = '请填写有效的数量。' + SPLIT_BLANK + '。';
// 拆出数量的唯一解析：运行页拆批面板和详情拆批窗共用。留空得 null（按最多可拆数量预检），写错得数量框上的字段错误。
function readSplitQuantity(text) {
  const value = text.trim();
  if (value === '') return { quantity: null, invalid: null };
  const quantity = parseDecimalText(value);
  return quantity === null
    ? { quantity, invalid: failure(INVALID_QUANTITY, { fields: [{ path: 'quantity', message: INVALID_QUANTITY }] }) }
    : { quantity, invalid: null };
}
// 详情拆批的数量：有物料需求时可留空，没有物料需求必须填，由后端判定。数量是确认窗的草稿（value / onChange 由确认窗持有），
// 改数量由宿主撤下旧预检（onEdit）。
function SplitQuantity({ value, onChange, disabled, loading, error, onPreview, onEdit }) {
  const [invalid, setInvalid] = React.useState(null);
  function inspect() {
    if (disabled) return;
    const read = readSplitQuantity(value);
    setInvalid(read.invalid);
    if (read.invalid === null) onPreview({ quantity: read.quantity });
  }
  return (
    <div className="toolbar">
      <Field label="拆出数量" path="quantity" error={invalid || error} hint={SPLIT_BLANK + '。'}>
        <input
          inputMode="numeric"
          value={value}
          disabled={disabled}
          onChange={(event) => {
            onChange(event.target.value);
            setInvalid(null);
            onEdit();
          }}
        />
      </Field>
      <Button icon="refresh-cw" busy={loading} disabled={disabled} onClick={inspect}>
        预检可开工数量
      </Button>
    </div>
  );
}
// 拆批预检的数量、编号与物料分配：运行页的拆批面板与批次详情的拆批窗共用。
function SplitPlan({ preview }) {
  return (
    <>
      <p>
        {preview.source_code} 原有 {count(preview.original_quantity)} 件：{preview.child_code} 先做{' '}
        {count(preview.quantity)} 件，原批保留 {count(preview.remaining_quantity)} 件。
      </p>
      <p>
        按拆批编号制度，这次拆出的是{WorkbenchTerms.split_tiers[preview.child_tier]}，编为 {preview.child_code}。
      </p>
      {preview.has_materials && (
        <p>
          按 {preview.as_of_date} 前的到料，可开工数量 {count(preview.startable_quantity)} 件。
        </p>
      )}
      <p>原批要至少留 1 件，最多可拆数量 {count(preview.maximum_quantity)} 件。</p>
      {preview.has_materials ? (
        <>
          <div className="wb-table-frame">
            <table className="tbl wb-table" aria-label="拆分物料分配">
              <thead>
                <tr>
                  <th>物料</th>
                  <th>拆出需求</th>
                  <th>剩余需求</th>
                  <th>拆出到料</th>
                  <th>剩余到料</th>
                </tr>
              </thead>
              <tbody>
                {preview.materials.map((row, i) => (
                  <tr key={i}>
                    <td>
                      {row.business_code} · {row.label}
                    </td>
                    <td>{B.amount(row.child_required)}</td>
                    <td>{B.amount(row.source_required)}</td>
                    <td>{supply(row.child_available, row.child_arrivals)}</td>
                    <td>{supply(row.source_available, row.source_arrivals)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p>物料需求按件数比例分配；整批固定耗料请先核对。到料分配包含后续到料，按各自日期可用。</p>
        </>
      ) : (
        <p>这个批次没有物料需求，按填写的数量拆出。</p>
      )}
      <p>两批分别计算设备换型和外协周期。</p>
    </>
  );
}
const materialSide = (side) =>
  side === null
    ? '无'
    : '需求 ' + B.amount(side.required_quantity) + ' · ' + supply(side.available_quantity, side.arrivals);
// 撤销拆批：卡的数量归回原批，物料需求按“物料 + 用料工序”归并；只有一方有、或两方没都按各自当前数量核对过的行要复核。
// 齐套照后端的规划结论分开说：撤销后详情与列表显示的有效齐套（parent_display_ready_status，算不出是“待核对”）与落库的维护齐套标记。
function UnsplitPlan({ preview }) {
  const review = preview.materials.filter((row) => row.review_required).length;
  return (
    <>
      <p>
        {preview.child_code} 的 {count(preview.returned_quantity)} 件归回 {preview.parent_code}：原批{' '}
        {count(preview.parent_quantity_before)} 件 → {count(preview.parent_quantity)} 件。
      </p>
      <p>
        撤销后删除 {preview.child_code} 和它的 {count(preview.deleted_operation_count)}{' '}
        道工序，这些工序上的设备、人员指定一并删除。
      </p>
      <p>
        撤销后 {preview.parent_code} 的齐套状态为{B.readyLabel(preview.parent_display_ready_status)}；手工标记为
        {B.label('ready_status', preview.parent_ready_status)}。
      </p>
      {preview.materials.length > 0 && (
        <div className="wb-table-frame">
          <table className="tbl wb-table" aria-label="撤销拆批物料归并">
            <caption className="wb-visually-hidden">撤销拆批物料归并</caption>
            <thead>
              <tr>
                <th scope="col">物料</th>
                <th scope="col">用料工序</th>
                <th scope="col">原批</th>
                <th scope="col">{preview.child_code}</th>
                <th scope="col">归并后</th>
                <th scope="col">复核</th>
              </tr>
            </thead>
            <tbody>
              {preview.materials.map((row, i) => (
                <tr key={i}>
                  <td>
                    {row.business_code} · {row.label}
                  </td>
                  <td>{row.sequence === null ? '开工前用料' : '第 ' + row.sequence + ' 道'}</td>
                  <td>{materialSide(row.parent)}</td>
                  <td>{materialSide(row.child)}</td>
                  <td>{materialSide(row.after)}</td>
                  <td>{row.review_required ? '需复核' : '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {review > 0 && <p>{count(review)} 条物料需求归并后要复核需求量，撤销后请到物料需求逐条核对。</p>}
    </>
  );
}

export { BulkRows, GenerationRows, SplitQuantity, SplitPlan, UnsplitPlan, readSplitQuantity, SPLIT_BLANK };
