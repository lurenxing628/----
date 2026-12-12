"""Connection-free candidate computation outside the frozen Windows HTTP GIL.

The parent's WorkbenchRunWorker alone owns admission, the scheduling lock and result
persistence. Only the admitted run row and decision baseline cross to the child;
a failed child is never recomputed here.
"""

import logging
import multiprocessing
import os
import threading

from core.errors import AppError, ErrorCode
from core.models.workbench_command import WorkbenchCommandRejected
from web.error_boundary import user_visible_app_error_message

_LOGGER = logging.getLogger(__name__)


def _parent_watchdog(control):
    # The child receives only the read end. OS closure of the parent's write end
    # also detects an abrupt parent crash. This child never writes a business DB.
    try:
        control.recv_bytes()
    except (EOFError, OSError):
        pass
    os._exit(71)


def _error_message(exc):
    if isinstance(exc, WorkbenchCommandRejected):
        return ("rejected", exc.code, str(exc), exc.status)
    if isinstance(exc, AppError):
        return ("app", exc.code.value, user_visible_app_error_message(exc), type(exc).__name__, str(exc))
    return ("failed", type(exc).__name__, str(exc))


def _raise_remote(error):
    if error[0] == "rejected":
        raise WorkbenchCommandRejected(error[1], error[2], error[3])
    if error[0] == "app":
        from core.services.workbench.run.worker import CHILD_EXCEPTION

        raise AppError(
            ErrorCode(error[1]),
            error[2],
            internal_details={CHILD_EXCEPTION: {"exception_type": error[3], "message": error[4]}},
        )
    raise RuntimeError("Candidate child failed: " + error[1] + ": " + error[2])


def _compute_child(row, decision_baseline, sender, control):
    threading.Thread(target=_parent_watchdog, args=(control,), daemon=True).start()
    try:
        from core.services.workbench.run.worker import compute_archived_run

        # Only the admitted run row and its decision baseline cross to the child.
        # No business database path, connection, runtime locks or clock enter here.
        result = compute_archived_run(row, decision_baseline)
        sender.send(("result", result))
    except Exception as exc:
        sender.send(("error", _error_message(exc)))
    finally:
        sender.close()


def _receive(process, receiver):
    while True:
        try:
            if not receiver.poll(0.1):
                if process.is_alive():
                    continue
                raise RuntimeError("Candidate child exited without a result")
            message = receiver.recv()
        except EOFError as exc:
            raise RuntimeError("Candidate child closed its result channel") from exc
        if message[0] == "error":
            _raise_remote(message[1])
        if message[0] != "result":
            raise RuntimeError("Invalid candidate child response")
        process.join(10)
        if process.is_alive() or process.exitcode != 0:
            raise RuntimeError("Candidate child did not exit cleanly after its result")
        return message[1]


def run_compute_in_process(row, decision_baseline):
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    child_control, parent_control = context.Pipe(duplex=False)
    process = context.Process(
        target=_compute_child,
        args=(row, decision_baseline, sender, child_control),
        name="aps-candidate-compute",
        daemon=True,
    )
    try:
        process.start()
        _LOGGER.info("Candidate read-only computation started: run_ref=%s child_pid=%s", row["run_ref"], process.pid)
        sender.close()
        child_control.close()
        return _receive(process, receiver)
    finally:
        parent_control.close()
        sender.close()
        child_control.close()
        receiver.close()
        if process.pid is not None:
            if process.is_alive():
                # Only this invocation's disposable, read-only child can be
                # terminated; the parent records failure, never a result.
                process.terminate()
                process.join()
            process.close()
