import { failure, hasSurroundingPySpace, isBlankPySpace, trimPySpace } from './shared/contract/kit.js';

function serialize(rows) {
  if (rows.length === 1 && isBlankPySpace(rows[0].seq) && isBlankPySpace(rows[0].op_type_name)) return '';
  return rows
    .map((row) => {
      let name = row.op_type_name;
      if (/[;；"]/.test(name) || hasSurroundingPySpace(name)) name = '"' + name.replace(/"/g, '""') + '"';
      return trimPySpace(row.seq) + ': ' + name;
    })
    .join('；');
}
function fromEntity(entity) {
  return entity.operations
    .filter((row) => row.status === 'active')
    .map((row) => ({ seq: String(row.sequence), op_type_name: row.label }));
}
const same = (a, b) => (!a && !b) || (!!a && !!b && a.op_type_name === b.op_type_name);
function sameRows(a, b) {
  return (
    a.length === b.length &&
    a.every((row, index) => row.seq === b[index].seq && row.op_type_name === b[index].op_type_name)
  );
}
const order = (a, b) => a.seq.length - b.seq.length || a.seq.localeCompare(b.seq);
function merge(before, local, latest) {
  const maps = [before, local, latest].map((rows) => new Map(rows.map((row) => [String(row.seq), row])));
  const rows = [],
    conflicts = [];
  new Set([...maps[0].keys(), ...maps[1].keys(), ...maps[2].keys()]).forEach((seq) => {
    const [base, draft, fresh] = maps.map((map) => map.get(seq));
    if (same(draft, base)) {
      if (fresh) rows.push(fresh);
    } else if (same(fresh, base) || same(draft, fresh)) {
      if (draft) rows.push(draft);
    } else conflicts.push({ seq, before: base || null, local: draft || null, latest: fresh || null });
  });
  return { rows: rows.sort(order), conflicts: conflicts.sort(order) };
}
function resolve(merged, choices) {
  if (merged.conflicts.some((row) => !['local', 'latest'].includes(choices[row.seq])))
    throw failure('请逐项选择冲突工序要保留的内容。');
  return merged.rows.concat(merged.conflicts.map((row) => row[choices[row.seq]]).filter(Boolean)).sort(order);
}
const ProcessRouteDraft = { serialize, fromEntity, sameRows, merge, resolve };

export { ProcessRouteDraft, serialize, fromEntity, sameRows, merge, resolve };
export default ProcessRouteDraft;
