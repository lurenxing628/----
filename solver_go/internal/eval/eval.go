// Package eval 计算 CMD_EVALUATE 的三种模式：
//
// ValidateOnly：试调与候选、分件采用共用的约束核对——下界、直接前序与合并外协组分裂、四类占用角色上的资源占用扫描线与
// 未证释放、候选采用的资源时间轴重叠（validate.go、occupancy.go）。
// RebaseReplay：把净调逐条按请求开工估时（estimate.go）；合并外协组整组同进退由宿主在发帧前结算。
// CascadeDrag：被拖行按请求开工估时，再沿同批单元拓扑序把受推挤的后道按最早可开工顺延（cascade.go）。
//
// 机台、人员一律经 internal/model 准入翻译成 model.ResourceID 后消费，资质、工时与停机判定由 model 给出的响应种子带出；
// 本包只核对与资源身份无关的表结构，再做前序、占用、估时与顺延的计算。时间是整数微秒、半开区间 [StartUs, EndUs)。
package eval

import (
	"aps/solver_go/internal/model"
	"aps/solver_go/internal/wire"
)

// Run 先由 model 准入资源、资质与日历，再核对本包名下各表的结构，最后按模式计算。准入不过时第三个返回值为 false，
// 拒绝码与出错行下标在第二个返回值里。
func Run(req wire.EvalRequest) (wire.EvalResponse, wire.AdmissionRejection, bool) {
	env, rejection, ok := model.AdmitEval(req)
	if !ok {
		return wire.EvalResponse{}, rejection, false
	}
	graph, rejection, ok := admit(&req)
	if !ok {
		return wire.EvalResponse{}, rejection, false
	}
	resp := env.Verdicts()
	switch req.Mode {
	case wire.EvalModeCascadeDrag:
		cascadeDrag(&env, &req, graph, &resp)
	case wire.EvalModeRebaseReplay:
		resp.AdjustResults = replay(&env, req.Adjustments)
	case wire.EvalModeValidateOnly:
		validate(&env, &req, &resp)
	}
	return resp, wire.AdmissionRejection{}, true
}
