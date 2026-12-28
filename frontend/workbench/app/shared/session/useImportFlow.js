import { useFormErrorReveal } from '../../ResourceControls.jsx';
import WorkbenchGuards from '../../WorkbenchGuards.js';
import { failure } from '../contract/kit.js';
import React from '../runtime/react.js';

const SINGLE_FILE_MESSAGE = '一次只能上传一个文件。';

function detectUploadFormat(file, formats) {
  if (/\.csv$/i.test(file.name) && formats.includes('csv')) return 'csv';
  if (/\.xlsx$/i.test(file.name) && formats.includes('xlsx')) return 'xlsx';
  return null;
}

function checkSingleFile(files) {
  if (!files.length) return { file: null, error: null };
  if (files.length > 1) return { file: null, error: failure(SINGLE_FILE_MESSAGE) };
  return { file: files[0], error: null };
}

// dirty 只交用户真实未保存的内容（已选待导入的文件、带着累积剔行的保留源）；提交在途由这里补上，确收后不再守卫。
// 预检读取、预检结果与确认勾选都不算草稿：它们跟着已选文件走，或者只是确认动作。
function useImportFlow({
  formats,
  command,
  preview,
  dirty,
  guardId,
  guardMessage,
  extraErrors = [],
  onCommitted,
  onClose,
  onCleanup,
}) {
  const [templateFormat, setTemplateFormat] = React.useState(formats[0]);
  const notified = React.useRef(null);
  const scopeRef = React.useRef(null);
  const previewFeedbackRef = React.useRef(null);
  const commandFeedbackRef = React.useRef(null);
  const done = command.phase === 'done';
  const guardOwner = WorkbenchGuards.useDirtyGuard({
    owner: guardId,
    dirty: !done && (dirty || command.busy),
    message: guardMessage,
  });
  useFormErrorReveal({
    error: [preview.error, ...extraErrors],
    scopeRef,
    feedbackRef: previewFeedbackRef,
  });
  useFormErrorReveal({
    error: command.error,
    scopeRef,
    feedbackRef: commandFeedbackRef,
  });

  React.useEffect(() => {
    if (!done) return;
    const key = command.result.receipt_ref;
    if (notified.current === key) return;
    notified.current = key;
    if (onCommitted) onCommitted(command.result);
  }, [done, command.result, onCommitted]);

  function acceptFiles(files) {
    const checked = checkSingleFile(files);
    if (checked.error || !checked.file) {
      return { accepted: false, file: null, uploadFormat: null, error: checked.error };
    }
    const uploadFormat = detectUploadFormat(checked.file, formats);
    if (!uploadFormat) {
      const unsupported =
        formats.length === 1 && formats[0] === 'xlsx'
          ? '请选择 .xlsx 格式的 Excel 文件。'
          : '请选择 CSV 或 XLSX 文件。';
      return { accepted: false, file: null, uploadFormat: null, error: failure(unsupported) };
    }
    return { accepted: true, file: checked.file, uploadFormat, error: null };
  }

  async function requestClose(detail, { locked = false } = {}) {
    if (command.busy || locked) return false;
    const confirmed = Boolean(detail && detail.guardConfirmed === true && detail.guardOwner === guardOwner);
    if (!done && !confirmed && !(await WorkbenchGuards.confirmLeave({ owner: guardOwner }))) return false;
    preview.cancel();
    onCleanup();
    if (!command.reset()) return false;
    onClose();
    return true;
  }

  return {
    templateFormat,
    setTemplateFormat,
    acceptFiles,
    done,
    guardOwner,
    requestClose,
    scopeRef,
    previewFeedbackRef,
    commandFeedbackRef,
  };
}

export { useImportFlow };
