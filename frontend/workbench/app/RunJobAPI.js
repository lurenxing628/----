import T from './shared/network/transport.js';
import { ref48, hex32, checker } from './shared/contract/kit.js';

const BASE = '/api/workbench/v1/scheduling';
const terminal = run => !!run && ['complete', 'partial', 'failed', 'interrupted'].includes(run.state);
const INVALID = '读到的排产数据不完整，请刷新重试。';
const check = checker(INVALID);

function accepted(v) {
  check(v.result === 'accepted' && ref48(v.run_ref)
    && hex32(v.receipt_ref) && typeof v.replayed === 'boolean');
  return v;
}
async function preview(inputRef, signal) {
  return (await T.preview(BASE + '/runs/preview', { input_ref: inputRef }, { signal, timeout: 30000 })).data;
}
async function accept(inputRef, writeToken, requestKey) {
  return accepted(await T.command(BASE + '/runs', {
    input_ref: inputRef,
    write_token: writeToken,
    request_key: requestKey
  }, { timeout: 30000 }));
}
async function get(runRef, signal) {
  check(ref48(runRef));
  return (await T.read(BASE + '/runs/' + runRef, {}, { signal, timeout: 30000 })).data;
}
const pollDelay = attempt => Math.min(30000, 2000 * Math.pow(2, Math.min(4, Math.max(0, attempt))));
const RunJobAPI = { preview, accept, get, terminal, pollDelay };
export { RunJobAPI, preview, accept, get, terminal, pollDelay };
export default RunJobAPI;
