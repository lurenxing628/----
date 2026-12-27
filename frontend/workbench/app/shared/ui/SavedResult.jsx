import React from '../runtime/react.js';
import { Button, ErrorBox, useFormErrorReveal } from '../../ResourceControls.jsx';

// 写后读结算（useWriteSettlement）的统一提示：重读进行中写“正在刷新…”；读回失败说明保存已确认、最新数据还没读回；
// 被别的读取取代时提示待刷新。两种情况都给「刷新保存结果」，只重读、不重新提交。读回成功不显示（宿主已关窗或接纳新基线）。
// subject 是这次要读回的内容，默认“列表和详情”；disabled 由宿主在别的操作进行中时传入。
function SavedResult({ settlement, subject = '列表和详情', disabled = false, children }) {
  const feedbackRef = React.useRef(null);
  useFormErrorReveal({ error: settlement.error, feedbackRef });
  if (settlement.done) return null;
  if (settlement.loading) return <p role="status">{'正在刷新' + subject + '…'}</p>;
  return (
    <div ref={feedbackRef} data-saved-result="">
      {settlement.error ? (
        <p role="alert">{'已保存成功，但' + subject + '还没刷新，请点「刷新结果」。'}</p>
      ) : (
        <p role="status">请点「刷新结果」查看最新数据。</p>
      )}
      {children || <ErrorBox error={settlement.error} />}
      <Button icon="refresh-cw" disabled={disabled} onClick={settlement.retry}>
        刷新结果
      </Button>
    </div>
  );
}

export { SavedResult };
