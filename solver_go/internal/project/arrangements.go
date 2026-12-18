package project

import "aps/solver_go/internal/wire"

// admitArrangements 核对行约束与占用共用的安排表：起止不倒置（点事件两端相等）；工序秩在表长之内，于是两位都能按
// 工序秩开定长数组去重；没有资源时下标为 0，有资源时落在本帧目录之内。
func admitArrangements(req *wire.ProjectRequest) (wire.AdmissionRejection, bool) {
	n := uint32(len(req.Arrangements))
	for i, a := range req.Arrangements {
		if a.EndUs < a.StartUs || a.OpIdx >= n ||
			!optionalIdxValid(a.HasMachine, a.MachineIdx, req.MachineCount) ||
			!optionalIdxValid(a.HasOperator, a.OperatorIdx, req.OperatorCount) {
			return wire.AdmissionRejection{Code: wire.RejectInvalidArrangement, SubjectIdx: uint32(i)}, false
		}
	}
	return wire.AdmissionRejection{}, true
}

// optionalIdxValid 是可选下标的规范编码：有值时小于 count，没有值时为 0。
func optionalIdxValid(has bool, idx, count uint32) bool {
	if has {
		return idx < count
	}
	return idx == 0
}
