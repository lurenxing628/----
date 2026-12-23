import React from '../runtime/react.js';

function isEntityNotFound(error) {
  return Boolean(error && error.status === 404 && error.code === 'entity_not_found');
}

function subjectGuardDirty(inactive, draftDirty, status) {
  if (status.done) return false;
  if (status.busy || status.unconfirmed) return true;
  return !inactive && Boolean(draftDirty);
}

function useSubjectLifecycle(subjectRef) {
  const hasSubject = subjectRef !== null && subjectRef !== undefined && subjectRef !== '';
  const targetRef = hasSubject ? subjectRef : null;
  const [record, setRecord] = React.useState(() => ({ ref: targetRef, phase: 'active' }));

  const phase = !Object.is(record.ref, targetRef) ? 'active' : record.phase;
  if (!Object.is(record.ref, targetRef)) {
    setRecord({ ref: targetRef, phase: 'active' });
  }

  const retire = React.useCallback(() => {
    if (!hasSubject) return;
    setRecord((prev) => {
      const base = Object.is(prev.ref, targetRef) ? prev.phase : 'active';
      return base === 'subject_retired' ? prev : { ref: targetRef, phase: 'subject_retired' };
    });
  }, [hasSubject, targetRef]);

  const markOutOfScope = React.useCallback(() => {
    if (!hasSubject) return;
    setRecord((prev) => {
      const base = Object.is(prev.ref, targetRef) ? prev.phase : 'active';
      if (base === 'subject_retired' || base === 'out_of_scope') return prev;
      return { ref: targetRef, phase: 'out_of_scope' };
    });
  }, [hasSubject, targetRef]);

  // 出域后重新读到主体（回到当前范围）就恢复活跃；已退役的主体不再恢复。
  const markActive = React.useCallback(() => {
    if (!hasSubject) return;
    setRecord((prev) =>
      Object.is(prev.ref, targetRef) && prev.phase === 'out_of_scope' ? { ref: targetRef, phase: 'active' } : prev,
    );
  }, [hasSubject, targetRef]);

  const retired = phase === 'subject_retired';
  const outOfScope = phase === 'out_of_scope';
  const inactive = retired || outOfScope;

  const guardDirty = React.useCallback(
    (draftDirty, status) => subjectGuardDirty(inactive, draftDirty, status),
    [inactive],
  );

  return React.useMemo(
    () => ({
      retired,
      outOfScope,
      inactive,
      retire,
      markOutOfScope,
      markActive,
      guardDirty,
    }),
    [retired, outOfScope, inactive, retire, markOutOfScope, markActive, guardDirty],
  );
}

export { isEntityNotFound, subjectGuardDirty, useSubjectLifecycle };
