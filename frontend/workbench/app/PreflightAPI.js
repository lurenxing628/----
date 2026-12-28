import APSResourceAPI from './resource-api.js';
import C from './PreflightContract.js';
import { equal } from './shared/contract/kit.js';
import T from './shared/network/transport.js';

// 排产检查只读写排产偏好、发预检：借用基础资料命名空间的读写通道。
const transport = APSResourceAPI.forNamespace('resources');

const PreflightAPI = {
  preferences(signal) {
    return transport.query('scheduling/preferences', {}, signal);
  },
  // 运行草稿拆成长期偏好与当次搜索深度：只写偏好（扣掉在用计划批次，与已存的相同就不写），交回服务端确认的偏好接上当次档位。
  async savePreferences(input, signal) {
    const current = (await transport.query('scheduling/preferences', {}, signal)).data;
    const { preference, tier } = C.splitRunDraft(input);
    const chassisSet = new Set(current.chassis_batch_refs);
    const filtered = chassisSet.size
      ? preference.batch_refs.filter((ref) => !chassisSet.has(ref))
      : preference.batch_refs;
    const target =
      filtered.length === preference.batch_refs.length ? preference : { ...preference, batch_refs: filtered };
    if (current.input !== null && equal(current.input, target)) return C.joinRunDraft(current.input, tier);
    const receipt = await transport.execute('scheduling/preferences', {
      request_key: T.requestKey('preferences'),
      input: { ...target, expected_config_digest: current.config_digest },
    });
    return C.joinRunDraft(receipt.data.input, tier);
  },
  preflight(input, signal) {
    return transport.preview('scheduling/preflight', input, signal);
  },
};
export { PreflightAPI };
export default PreflightAPI;
