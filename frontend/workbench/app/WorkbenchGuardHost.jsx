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
        title="离开前确认"
        icon="circle-alert"
        onClose={close}
        footer={
          <>
            <Button onClick={close}>留在当前页面</Button>
            <Button className="btn danger" onClick={() => G.resolvePrompt(prompt.id, true)}>
              放弃未保存内容并继续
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
          <p>继续将放弃尚未保存的输入。</p>
        </div>
      </Modal>
    </div>,
    document.body,
  );
}

export { WorkbenchGuardHost };
export default WorkbenchGuardHost;
