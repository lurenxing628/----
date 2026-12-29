const INTERRUPT_EVENTS = ['keydown', 'pointerdown', 'wheel', 'touchstart'];

function watchUserInterrupt(onCancel, keepFocus) {
  let active = true;
  function dispose() {
    if (!active) return;
    active = false;
    for (const type of INTERRUPT_EVENTS) window.removeEventListener(type, cancel, true);
    window.removeEventListener('focusin', onFocusIn, true);
  }
  function cancel() {
    dispose();
    onCancel();
  }
  function onFocusIn(event) {
    const target = event.target;
    if (!target || target === document.body) return;
    if (keepFocus && keepFocus(target)) return;
    cancel();
  }
  for (const type of INTERRUPT_EVENTS) window.addEventListener(type, cancel, true);
  window.addEventListener('focusin', onFocusIn, true);
  return dispose;
}

export { watchUserInterrupt };
