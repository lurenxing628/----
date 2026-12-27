import React from '../runtime/react.js';

export function SegmentedButtons({ value, options, onChange, label, disabled = false }) {
  function select(id) {
    if (id !== value) onChange(id);
  }
  function move(event) {
    const index = options.findIndex(([id]) => id === value);
    let next;
    switch (event.key) {
      case 'Home':
        next = 0;
        break;
      case 'End':
        next = options.length - 1;
        break;
      case 'ArrowLeft':
        next = (index + options.length - 1) % options.length;
        break;
      case 'ArrowRight':
        next = (index + 1) % options.length;
        break;
      default:
        return;
    }
    event.preventDefault();
    select(options[next][0]);
    event.currentTarget.children[next].focus();
  }
  return (
    <div className="wb-segment" role="group" aria-label={label} onKeyDown={move}>
      {options.map(([id, text]) => (
        <button
          type="button"
          key={id}
          disabled={disabled}
          aria-pressed={value === id}
          tabIndex={value === id ? 0 : -1}
          onClick={() => select(id)}
        >
          {text}
        </button>
      ))}
    </div>
  );
}
