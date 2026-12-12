import APSResourceAPI from './resource-api.js';
import { equal } from './shared/contract/kit.js';

// 排产检查只读写排产偏好、发预检：借用基础资料命名空间的读写通道。
const transport = APSResourceAPI.forNamespace('resources');
async function executePreferences(entry) {
  const receipt = await transport.execute('scheduling/preferences', {
    request_key: entry.requestKey,
    write_token: entry.writeToken,
    input: entry.payload.input
  });
  return receipt.data.input;
}
const PreflightAPI = {
  preferences(signal) { return transport.query('scheduling/preferences', {}, signal); },
  async savePreferences(input, signal, prefKey) {
    const current = (await transport.query('scheduling/preferences', {}, signal)).data;
    const chassisSet = new Set(current.chassis_batch_refs);
    const filtered = chassisSet.size ? input.batch_refs.filter(ref => !chassisSet.has(ref)) : input.batch_refs;
    const target = filtered.length === input.batch_refs.length ? input : { ...input, batch_refs: filtered };
    if (current.input !== null && equal(current.input, target)) return current.input;
    const entry = prefKey.acquire(current.write_context.write_token, { input: target });
    return executePreferences(entry);
  },
  replayPreferences(prefKey) {
    return executePreferences(prefKey.frozen());
  },
  preflight(input, signal) {
    return transport.preview('scheduling/preflight', input, signal);
  }
};
export { PreflightAPI };
export default PreflightAPI;
