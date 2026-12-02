import APSResourceAPI from './resource-api.js';
import { equal } from './shared/contract/kit.js';

// 排产检查只读写排产偏好、发预检：借用基础资料命名空间的读写通道。
const transport = APSResourceAPI.forNamespace('resources');
async function executePreferences(entry) {
  const input = entry.payload.input;
  await transport.execute('scheduling/preferences', {
    request_key: entry.requestKey,
    write_token: entry.writeToken,
    input
  });
  return input;
}
const PreflightAPI = {
  preferences(signal) { return transport.query('scheduling/preferences', {}, signal); },
  async savePreferences(input, signal, prefKey) {
    const current = (await transport.query('scheduling/preferences', {}, signal)).data;
    if (current.input !== null && equal(current.input, input)) return input;
    const entry = prefKey.acquire(current.write_context.write_token, { input });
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
