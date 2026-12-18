package model

import (
	"testing"

	"aps/solver_go/internal/wire"
)

type resourcePair struct{ machine, operator ResourceID }

// 目录是 3 台机、4 名人员：机台 m 是 m，人员 o 是 3+o，没填的一侧是 NoResource。
func TestResourceIDNumbering(t *testing.T) {
	env := mustAdmit(t, validateFrame())
	if got := env.ResourceCount(); got != 7 {
		t.Fatalf("ResourceCount = %d，期望 7", got)
	}
	for r, want := range []bool{true, true, true, false, false, false, false} {
		if got := env.IsMachine(ResourceID(r)); got != want {
			t.Errorf("IsMachine(%d) = %v，期望 %v", r, got, want)
		}
	}
	pairs := []struct {
		name string
		got  resourcePair
		want resourcePair
	}{
		{"占用段 0", pair(env.OccIntervalResources(0)), resourcePair{2, 6}},
		{"占用段 1", pair(env.OccIntervalResources(1)), resourcePair{NoResource, NoResource}},
		{"释放核对 0", pair(env.OccCheckResources(0)), resourcePair{2, NoResource}},
		{"释放核对 1", pair(env.OccCheckResources(1)), resourcePair{NoResource, 6}},
		{"采用段 0", pair(env.AdoptSegmentResources(0)), resourcePair{NoResource, 6}},
		{"采用段 1", pair(env.AdoptSegmentResources(1)), resourcePair{2, NoResource}},
	}
	for _, p := range pairs {
		if p.got != p.want {
			t.Errorf("%s：%v，期望 %v", p.name, p.got, p.want)
		}
	}
	replay := mustAdmit(t, replayFrame())
	cascade := mustAdmit(t, cascadeFrame())
	singles := []struct {
		name      string
		got, want ResourceID
	}{
		{"持有者 0（机台）", env.OccHolderResource(0), 2},
		{"持有者 1（人员）", env.OccHolderResource(1), 6},
		{"外协调整", replay.AdjustmentOperator(0), NoResource},
		{"自制调整", replay.AdjustmentOperator(1), 6},
		{"外协顺延行", cascade.CascadeOperator(1), NoResource},
		{"自制顺延行", cascade.CascadeOperator(2), 6},
	}
	for _, s := range singles {
		if s.got != s.want {
			t.Errorf("%s：%d，期望 %d", s.name, s.got, s.want)
		}
	}
}

func pair(machine, operator ResourceID) resourcePair { return resourcePair{machine, operator} }

// 人员 1 在周一只许加急：经 ResourceID 3+1 推工时要落到人员 1 的日历上，而人员 0 用全局日历。
func TestForwardTranslatesOperatorResource(t *testing.T) {
	req := durFrame(nil)
	req.MachineCount = 3
	req.CalMachines = []wire.CalMachineRow{{State: active}, {State: active}, {State: active}}
	env := mustAdmit(t, req)
	cases := []struct {
		name          string
		operator      ResourceID
		urgent        bool
		slot, endWant int64
	}{
		{"人员 0 普通", 3, false, at(monday, 8), at(monday, 9)},
		{"人员 1 普通推到周二", 4, false, at(monday+1, 8), at(monday+1, 9)},
		{"人员 1 加急", 4, true, at(monday, 8), at(monday, 9)},
	}
	for _, c := range cases {
		slot, end, ok := env.Forward(c.operator, c.urgent, at(monday, 8), hourUs)
		if !ok || slot != c.slot || end != c.endWant {
			t.Errorf("%s：Forward = (%d, %d, %v)，期望 (%d, %d, true)", c.name, slot, end, ok, c.slot, c.endWant)
		}
	}
}
