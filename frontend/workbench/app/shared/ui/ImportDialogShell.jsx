import React from '../runtime/react.js';
import { Button, Icon } from '../../ResourceControls.jsx';
import { pickFiles, dropFiles } from './file-input.js';

const TEMPLATE_FORMATS = ['xlsx', 'csv'];

function ImportFormatToggle({ value, onChange, disabled }) {
  return (
    <div className="rm-format">
      <span className="seclabel">文件格式</span>
      <div className="seg" role="group" aria-label="文件格式">
        {TEMPLATE_FORMATS.map((format) => (
          <button
            key={format}
            type="button"
            disabled={disabled}
            className={value === format ? 'on' : ''}
            aria-pressed={value === format}
            onClick={() => onChange(format)}
          >
            {format === 'xlsx' ? 'Excel (.xlsx)' : 'CSV (.csv)'}
          </button>
        ))}
      </div>
    </div>
  );
}

function ImportTemplateRow({ title, subtitle, disabled, onDownload, extraActions }) {
  return (
    <div className="tmpl-row">
      <span className="tmpl-ico">
        <Icon name="file-input" />
      </span>
      <div>
        <div className="tmpl-t">{title}</div>
        {subtitle && <div className="tmpl-s">{subtitle}</div>}
      </div>
      {extraActions}
      <Button className="mini" transfer="template" disabled={disabled} onClick={onDownload}>
        下载模板
      </Button>
    </div>
  );
}

function ImportFilePicker({ fileName, subtitle, accept, ariaLabel, dropTitle, dropSubtitle, disabled, onFiles }) {
  let inputNode = null;
  const handleDrop = (event) => {
    event.preventDefault();
    if (!disabled) onFiles(dropFiles(event));
  };
  const handlePick = (event) => {
    if (!disabled) onFiles(pickFiles(event));
  };
  if (!fileName) {
    return (
      <div
        className="drop rm-upload"
        aria-disabled={disabled}
        onDragOver={(event) => event.preventDefault()}
        onDrop={handleDrop}
      >
        <div className="di">
          <Icon name="file-input" />
        </div>
        <div className="dt">{dropTitle}</div>
        <div className="ds">{dropSubtitle}</div>
        <input type="file" aria-label={ariaLabel} accept={accept} disabled={disabled} onChange={handlePick} />
      </div>
    );
  }
  return (
    <div className="tmpl-row" onDragOver={(event) => event.preventDefault()} onDrop={handleDrop}>
      <span className="tmpl-ico">
        <Icon name="file-input" />
      </span>
      <div>
        <div className="tmpl-t">{fileName}</div>
        <div className="tmpl-s">{subtitle}</div>
      </div>
      <input
        ref={(node) => {
          inputNode = node;
        }}
        className="wb-visually-hidden"
        tabIndex={-1}
        type="file"
        aria-label={ariaLabel}
        accept={accept}
        disabled={disabled}
        onChange={handlePick}
      />
      <Button
        icon="file-input"
        disabled={disabled}
        onClick={() => {
          if (inputNode) inputNode.click();
        }}
      >
        更换文件
      </Button>
    </div>
  );
}

export { ImportFormatToggle, ImportTemplateRow, ImportFilePicker };
