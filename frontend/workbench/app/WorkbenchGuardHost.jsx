import React, { createPortal } from './shared/runtime/react.js';
import G from './WorkbenchGuards.js';
import ResourceControls from './ResourceControls.jsx';

function WorkbenchGuardHost() {
  const { Modal, Button } = ResourceControls;
  const [prompt, setPrompt] = React.useState(G.getPrompt);
  React.useLayoutEffect(() => G.subscribe(setPrompt), []);
  if (!prompt) return null;
  const close = () => G.resolvePrompt(prompt.id, false);
  return createPortal(
    <div className="plana wb-guard-host">
      <Modal
        title="继续操作前确认"
        icon="circle-alert"
        onClose={close}
        footer={
          <>
            <Button onClick={close}>留在当前页面</Button>
            <Button className="btn danger" onClick={() => G.resolvePrompt(prompt.id, true)}>
              确认继续
            </Button>
          </>
        }
      >
        <div className="modal-b">
          <ul>
            {prompt.messages.map((message) => (
              <li key={message}>{message}</li>
            ))}
          </ul>
          <p>
            若离开当前页面或关闭弹窗，未保存的修改不会保留；若为原地刷新（保留草稿），已填草稿仍会保留供核对差异，仅放弃上次未确认操作的原重试入口。
          </p>
        </div>
      </Modal>
    </div>,
    document.body,
  );
}

export { WorkbenchGuardHost };
export default WorkbenchGuardHost;
