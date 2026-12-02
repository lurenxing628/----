'use strict';
// 组件契约测试共用的命令会话替身：补齐每个命令会话都交出的统一协议部分，各用例只写自己关心的字段——
// 空失败反馈 { error: null, rejection: null }（取自 command-session.js 的 NO_FAILURE；带真实错误或拒绝事件的用例自己写）、
// clearRejection（发布式预检成功发布非空值时会调它；替身默认什么也不清，关心清理的用例自己写）与写入依据登记表。
// 返回的就是传入的对象本身，用例可以继续改它的字段。
// 登记表用真实 createBasisLedger：按契约测试的编译加载路径把 write-basis.js 编进本模块自己的 vm 上下文取用，每个替身一张独立登记表。
// 替身登记表比较先后用的是同一个 vm 里那份 shared/network/read-arrival.js：生产上读取到达由 transport 出口登记，
// 用替身登记表又要模拟“拒绝之后读到新资料”的用例，在交出模拟响应时用 arrive(read) 登记（每份模拟响应是新对象）。
// tests/_support/gantt_current_runtime.cjs 把它挂在 h.commandStub 上，在那个运行时里执行的契约直接用 h.commandStub。
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { compile } = require('../../scripts/workbench/compile.cjs');

const appDir = path.resolve(__dirname, '../../frontend/workbench/app');
const runtime = vm.createContext({});
runtime.window = runtime;
function frontendModule(relPath) {
  if (!runtime.__wbRuntime || !runtime.__wbRuntime.hasModule(relPath)) {
    const code = fs.readFileSync(path.join(appDir, relPath), 'utf8');
    for (const out of compile({ sources: [{ path: relPath, code }], check_combined: false }).outputs) {
      vm.runInContext(out.code, runtime, { filename: out.path });
    }
  }
  return runtime.__wbRuntime.getModule(relPath);
}

function commandStub(fields) {
  return Object.assign(fields, {
    ...frontendModule('shared/session/command-session.js').NO_FAILURE, clearRejection: () => false,
    ...fields, ledger: frontendModule('shared/session/write-basis.js').createBasisLedger()
  });
}

function arrive(read) {
  return frontendModule('shared/network/read-arrival.js').recordArrival(read);
}
module.exports = { commandStub, arrive };
