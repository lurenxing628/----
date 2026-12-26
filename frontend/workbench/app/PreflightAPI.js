import APSResourceAPI from './resource-api.js';
import C from './PreflightContract.js';
import { equal } from './shared/contract/kit.js';

// 排产检查只读写排产偏好、发预检：借用基础资料命名空间的读写通道。
const transport = APSResourceAPI.forNamespace('resources');
// 实际保存与同键重放共用：载荷是这次意图冻结的长期偏好，交回服务端确认的偏好接上冻结时的当次搜索深度。
async function executePreferences(entry) {
  const receipt = await transport.execute('scheduling/preferences', {
    request_key: entry.requestKey,
    write_token: entry.writeToken,
    input: entry.payload.input,
  });
  return C.joinRunDraft(receipt.data.input, entry.meta.search_depth_tier);
}
const PreflightAPI = {
  preferences(signal) {
    return transport.query('scheduling/preferences', {}, signal);
  },
  // 运行草稿拆成长期偏好与当次搜索深度：只写偏好（扣掉在用计划批次，与已存的相同就不写），当次档位随这次保存意图冻结在 meta。
  // 实际保存、未变快路与超时后同键重放（replayPreferences）都交回「服务端确认的偏好 + 这次意图的档位」。
  async savePreferences(input, signal, prefKey) {
    const current = (await transport.query('scheduling/preferences', {}, signal)).data;
    const { preference, tier } = C.splitRunDraft(input);
    const chassisSet = new Set(current.chassis_batch_refs);
    const filtered = chassisSet.size
      ? preference.batch_refs.filter((ref) => !chassisSet.has(ref))
      : preference.batch_refs;
    const target =
      filtered.length === preference.batch_refs.length ? preference : { ...preference, batch_refs: filtered };
    if (current.input !== null && equal(current.input, target)) return C.joinRunDraft(current.input, tier);
    return executePreferences(
      prefKey.acquire(current.write_context.write_token, { input: target }, { search_depth_tier: tier }),
    );
  },
  replayPreferences(prefKey) {
    return prefKey.runReplay(executePreferences);
  },
  preflight(input, signal) {
    return transport.preview('scheduling/preflight', input, signal);
  },
};
export { PreflightAPI };
export default PreflightAPI;
