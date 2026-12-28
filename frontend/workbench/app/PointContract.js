const isPoint = (row) => Boolean(row) && row.event_kind === 'point';
function overlaps(row, low, high) {
  return isPoint(row) ? low <= row.start && row.start < high : row.start < high && row.end > low;
}
const PointContract = { isPoint, overlaps };
export { PointContract, isPoint, overlaps };
export default PointContract;
