import React from './shared/runtime/react.js';
import FieldAPI from './FieldAPI.js';
import { Button, Modal, ErrorBox, Feedback, Conflicts } from './FieldControls.jsx';
import APSWorkbenchTransport from './shared/network/transport.js';
import WorkbenchGuards from './WorkbenchGuards.js';
import { useSnapshotTicket } from './shared/session/query.js';
import { usePublishedPreview } from './shared/session/preview-session.js';
import { failure } from './shared/contract/kit.js';
import { pickFiles } from './shared/ui/file-input.js';

const fileToken = value => value.write_context.write_token;

function FieldFiles({ scope, snapshot, onRefreshSnapshot, command, onClose, onDone }) {
  const [originalScope] = React.useState(() => scope);
  const [file, setFile] = React.useState(null), [error, setError] = React.useState(null), [busy, setBusy] = React.useState(false);
  const input = React.useRef(null), active = React.useRef(true), controller = React.useRef(null), guardId = React.useId();
  const ticket = useSnapshotTicket(snapshot, signal => onRefreshSnapshot(originalScope, signal));
  // 文件预检绑定所选文件（读取范围开窗即定）：换文件撤旧预检并结束上一份文件的拒绝反馈，途中换了文件的晚到结果不发布。
  // 能否确认只由预检会话回答：确认被拒按票撤下；同一文件重检被服务端明确否决或判过期撤下，结果未知的失败保留上次预检。
  const previewSession = usePublishedPreview({ intent: command, guardOwner: guardId, getSubject: () => file, tokenOf: fileToken });
  const preview = previewSession.value, activeBusy = busy || previewSession.loading;
  const done = command.phase === 'done', locked = activeBusy || command.busy || done, editLocked = locked || command.unconfirmed;
  // 结果未知时按冻结原键重放；否则只能确认当前已发布且可确认的预检。预检撤下后重放入口在 Feedback（不依赖预检）。
  const confirmable = !locked && (command.unconfirmed || (preview !== null && preview.can_confirm));
  const guardOwner = WorkbenchGuards.useDirtyGuard({ owner: guardId, dirty: !done && (!!file || !!preview || command.busy || command.unconfirmed),
    message: '报工文件导入尚未完成，离开会放弃已选文件、预检结果或未确认的提交。' });
  React.useEffect(() => {
    active.current = true;
    return () => { active.current = false; if (controller.current) { controller.current.abort(); controller.current = null; } };
  }, []);
  // 确认被判过期还说明预检所用的读快照也旧了：下次预检先续读快照。
  React.useEffect(() => {
    if (command.stale) ticket.markStale();
  }, [command.stale, ticket]);
  async function close(detail) {
    if (activeBusy || command.busy) return;
    if (!done && !(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner) && !await WorkbenchGuards.confirmLeave({ owner: guardOwner })) return;
    if (command.unconfirmed) command.abandon();
    onClose();
  }
  function chooseFile(files) {
    if (editLocked) return;
    setFile(files[0] || null); previewSession.clear();
    command.clearRejection({ includeStale: true });
    setError(null);
  }
  async function previewFile() {
    if (!file || !/\.xlsx$/i.test(file.name) || file.size > 8 * 1024 * 1024) {
      previewSession.clearError();
      setError(failure('请选择不超过 8 MB 的 XLSX 文件。'));
      return;
    }
    await previewSession.run(async (signal, { isCurrent }) => {
      setError(null);
      const response = await ticket.withFresh(snap => FieldAPI.previewFile(file, originalScope, snap, signal), { isAlive: isCurrent, signal });
      return response === undefined ? undefined : response.data;
    });
  }
  function confirm() {
    if (!confirmable) return;
    if (command.unconfirmed) command.replay();
    else command.submit('execution', 'import_confirm', preview.preview_ref, preview.write_context, { preview_ref: preview.preview_ref });
  }
  async function run(action) {
    if (locked) return;
    if (action === 'preview') {
      await previewFile();
      return;
    }
    if (controller.current) controller.current.abort();
    const currentController = new AbortController();
    controller.current = currentController;
    setError(null); previewSession.clearError(); setBusy(true);
    const isAlive = () => active.current && controller.current === currentController && !currentController.signal.aborted;
    try {
      if (action === 'errors') {
        // 类型、魔数和带 .xlsx 后缀的文件名都由 transport 校验，这里按后端文件名存盘。
        const download = await FieldAPI.downloadErrors(preview.preview_ref, currentController.signal);
        if (isAlive()) APSWorkbenchTransport.saveBlob(download.filename, download.blob);
      } else {
        const download = await ticket.withFresh(snap => FieldAPI.download(action, originalScope, snap, currentController.signal), { isAlive, signal: currentController.signal });
        if (download && isAlive()) APSWorkbenchTransport.saveBlob(download.filename, download.blob);
      }
    } catch (error) { if (isAlive() && error.name !== 'AbortError') setError(error); }
    finally {
      if (controller.current === currentController) {
        controller.current = null;
        if (active.current) setBusy(false);
      }
    }
  }
  return <Modal title="报工文件" icon="file-input" guardOwner={guardOwner} locked={activeBusy || command.busy} onClose={close} footer={<>
    <Button onClick={close} disabled={activeBusy || command.busy}>{done ? '关闭' : '取消'}</Button>
    {!preview && <Button icon="search" disabled={editLocked || !file} onClick={() => run('preview')}>开始预检</Button>}
    {preview && !done && <Button transfer="import" className="btn primary" disabled={!confirmable}
      reason={command.unconfirmed || preview.can_confirm ? '' : '文件存在问题，未写入任何报工。'} onClick={confirm}>确认导入</Button>}</>}>
    <div className="modal-b"><div className="field-toolbar" style={{ padding: '0 0 14px' }}><Button transfer="template" disabled={locked} onClick={() => run('template')}>下载模板</Button><Button transfer="export" disabled={locked} onClick={() => run('export')}>导出当前范围</Button></div>
      <div className="field-note">XLSX · 任务编号、工序范围、单件编号已预填，不可修改</div>
      <div className="field-upload"><Button icon="folder-open" disabled={editLocked} onClick={() => input.current.click()}>选择文件</Button><span>{file ? file.name : '尚未选择文件'}</span>
        <input ref={input} hidden type="file" accept=".xlsx" aria-label="报工 XLSX 文件" disabled={editLocked} onChange={event => chooseFile(pickFiles(event))} /></div>
      {activeBusy && <p role="status">正在核对文件和现场记录…</p>}
      {preview && <><div className="field-files-summary">{[['total', '行数'], ['changed', '变更'], ['unchanged', '重复'], ['blank', '空白'], ['rejected', '问题']].map(([key, label]) => <span key={key}>{label} <b>{preview.summary[key]}</b></span>)}</div>
        {!done && !command.busy && !command.unconfirmed && <p role="status">{preview.can_confirm ? '预检通过，尚未写入报工。' : preview.summary.rejected ? '预检未通过，未写入任何报工。' : '没有可导入的实际记录，未写入报工。'}</p>}
        <div className="field-scroll wb-table-frame" data-sticky-head tabIndex="0" aria-label="文件预检表格滚动区"><table className="field-table wb-table" aria-label="文件逐行预检"><caption className="wb-visually-hidden">当前文件逐行预检结果</caption><thead><tr><th scope="col">Excel 行号</th><th scope="col">处理结果</th><th scope="col">问题</th></tr></thead><tbody>{preview.rows.map((row, index) => <tr key={index}><td>{row.row}</td><td>{({ create: '新增', supplement: '补齐', unchanged: '重复', blank: '空白', rejected: '拒绝' })[row.result] || '待核对'}</td><td>{row.errors.map((item, issue) => <div key={issue}>{item.message}<Conflicts rows={item.conflicts} /></div>)}</td></tr>)}</tbody></table></div>
        {preview.summary.rejected > 0 && <Button transfer="export" disabled={locked} onClick={() => run('errors')}>下载问题清单</Button>}
        {!locked && <Button icon="refresh-cw" onClick={() => run('preview')}>重新预检</Button>}</>}
      <ErrorBox error={error || previewSession.error} /><Feedback command={command} onDone={onDone} />
    </div>
  </Modal>;
}
export { FieldFiles };
export default FieldFiles;
