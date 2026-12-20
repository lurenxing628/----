package project

import (
	"fmt"
	"strings"
	"testing"

	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 日历日位的测试经 Run 走组合帧的完整准入与计算，日历内核用真实实现；本文件只核本位自己的职责：查询准入、按查询顺序首尾相接的
// 输出、两个计数与明细开关、投影交给计划占用复用。

const (
	calDayWed = int32(20705) // 2026-09-09 周三，即 dayBase 那天
	calDayThu = calDayWed + 1
	calDayFri = calDayWed + 2
	calDaySat = calDayWed + 3
)

// calDayRequest 是一帧只置日历日位的请求。视界 09-08（周二，只作前一日）至 09-16（周三）；时段集 0 默认 08:30-11:50、13:30-17:30，
// 1 为空，2 夜班 20:00-06:00，3 为 08:00-12:00。09-10 周四是假期行（只许普通件、8000bp、08:00-12:00），09-11 周五是夜班行。
// 机台 0 在用、停机 10:00-11:00 与 11:00-13:45 首尾相接；机台 1 停用、停机 09:00-10:00。人员 0 继承全局，人员 1 在 09-09 有个人行
// （12000bp、08:00-12:00），人员 2 的班次档失效。
func calDayRequest() wire.ProjectRequest {
	return wire.ProjectRequest{
		OutputMask: wire.BitCalendarDays, MachineCount: 2, OperatorCount: 3,
		CalFirstDay: calDayWed - 1, CalLastDay: calDayWed + 7,
		CalPeriodSets: []wire.CalPeriodSetRow{{Count: 2}, {Count: 0}, {Count: 1}, {Count: 1}},
		CalPeriods:    []wire.CalPeriodRow{{LowMin: 510, HighMin: 710}, {LowMin: 810, HighMin: 1050}, {LowMin: 1200, HighMin: 1800}, {LowMin: 480, HighMin: 720}},
		CalGlobalDays: []wire.CalGlobalDayRow{
			{Day: calDayThu, Holiday: true, AllowNormal: true, EffBp: 8000, PeriodSet: 3},
			{Day: calDayFri, AllowNormal: true, AllowUrgent: true, EffBp: 10000, PeriodSet: 2},
		},
		CalPersonalDays: []wire.CalPersonalDayRow{{OperatorIdx: 1, Day: calDayWed, AllowNormal: true, AllowUrgent: true, EffBp: 12000, PeriodSet: 3}},
		CalMachines:     []wire.CalMachineRow{{State: wire.CalResourceActive}, {State: wire.CalResourceInactive}},
		CalOperators: []wire.CalOperatorRow{
			{State: wire.CalResourceActive, MaxMachines: 1}, {State: wire.CalResourceActive, MaxMachines: 1}, {State: wire.CalResourceActive, Shift: wire.CalShiftInvalid, MaxMachines: 1},
		},
		Downtimes: []wire.DowntimeInputRow{
			{MachineIdx: 0, StartUs: hm(11, 0), EndUs: hm(13, 45)}, {MachineIdx: 0, StartUs: hm(10, 0), EndUs: hm(11, 0)},
			{MachineIdx: 1, StartUs: hm(9, 0), EndUs: hm(10, 0)},
		},
	}
}

func calDayPolicyQuery(kind wire.CalSubjectKind, idx uint32, first int32, count uint32) wire.CalDayPolicyQueryRow {
	return wire.CalDayPolicyQueryRow{Kind: kind, Idx: idx, FirstDay: first, DayCount: count}
}

// calDayProject 给请求登记一个窗口与一个投影查询。
func calDayProject(req *wire.ProjectRequest, kind wire.CalSubjectKind, idx uint32, start, end int64) {
	req.Windows = append(req.Windows, wire.WindowInputRow{StartUs: start, EndExclUs: end})
	req.CalDayProjectionQueries = append(req.CalDayProjectionQueries,
		wire.CalDayProjectionQueryRow{Kind: kind, Idx: idx, WindowIdx: uint32(len(req.Windows) - 1)})
}

var (
	calDayStates = [...]string{wire.CalStateWorking: "working", wire.CalStateRest: "rest", wire.CalStateInvalid: "invalid"}
	calDayTypes  = [...]string{wire.CalTypeWorkday: "workday", wire.CalTypeHoliday: "holiday", wire.CalTypeWeekend: "weekend"}
)

func calDaySpans(spans []wire.CalDaySpanRow) string {
	var b strings.Builder
	for _, s := range spans {
		fmt.Fprintf(&b, " [%s,%s)", clock(s.StartUs), clock(s.EndUs))
	}
	return b.String()
}

// calDayRender 按查询顺序切开响应：策略行按 WindowCount 取截断窗，自然日行按两个计数取本日班段与停机（明细表为空时不取）。
// 有效量按万分比还原成时长。
func calDayRender(req wire.ProjectRequest) string {
	resp, rejection, ok := Run(req)
	if !ok {
		return fmt.Sprintf("reject %s subject=%d\n", rejectNames[rejection.Code], rejection.SubjectIdx)
	}
	var b strings.Builder
	row, window := 0, 0
	for i, q := range req.CalDayPolicyQueries {
		for k := 0; k < int(q.DayCount); k++ {
			p := resp.CalDayPolicies[row]
			fmt.Fprintf(&b, "policy %d %s %s eff=%d n=%t u=%t", i, calDayStates[p.State], calDayTypes[p.DayType], p.EffBp, p.AllowNormal, p.AllowUrgent)
			if p.HasPeriodSet {
				fmt.Fprintf(&b, " set=%d", p.PeriodSet)
			}
			b.WriteString(calDaySpans(resp.CalDayPolicyWindows[window : window+int(p.WindowCount)]))
			window += int(p.WindowCount)
			if req.CalDayNeedOwned {
				fmt.Fprintf(&b, " owned=%s", dur(resp.CalDayOwned[row].OwnedUs))
			}
			b.WriteString("\n")
			row++
		}
	}
	piece, downtime := 0, 0
	for _, d := range resp.CalDayNaturalDays {
		fmt.Fprintf(&b, "day known=%t pieces=%d downtimes=%d avail=%s/%s normal=%s/%s urgent=%s/%s dt=%s/%s\n",
			d.Known, d.PieceCount, d.DowntimeCount, dur(d.AvailableUs), dur(d.EffectiveScaled/10000),
			dur(d.NormalAvailableUs), dur(d.NormalEffectiveScaled/10000), dur(d.UrgentAvailableUs), dur(d.UrgentEffectiveScaled/10000),
			dur(d.DowntimeScopeUs), dur(d.DowntimeAvailableUs))
		if !req.CalDayNeedPieces {
			continue
		}
		for _, p := range resp.CalDayPieces[piece : piece+int(d.PieceCount)] {
			fmt.Fprintf(&b, "  piece [%s,%s) day=%+d eff=%d n=%t u=%t prov=%d\n",
				clock(p.StartUs), clock(p.EndUs), p.PolicyDay-calDayWed, p.EffBp, p.AllowNormal, p.AllowUrgent, p.Provenance)
		}
		piece += int(d.PieceCount)
		if spans := resp.CalDayDowntimes[downtime : downtime+int(d.DowntimeCount)]; len(spans) > 0 {
			fmt.Fprintf(&b, "  downtime%s\n", calDaySpans(spans))
		}
		downtime += int(d.DowntimeCount)
	}
	fmt.Fprintf(&b, "tables policies=%d windows=%d owned=%d days=%d pieces=%d downtimes=%d\n",
		len(resp.CalDayPolicies), len(resp.CalDayPolicyWindows), len(resp.CalDayOwned), len(resp.CalDayNaturalDays),
		len(resp.CalDayPieces), len(resp.CalDayDowntimes))
	return b.String()
}

func TestCalendarDaysPolicyGolden(t *testing.T) {
	req := calDayRequest()
	req.CalDayNeedOwned = true
	req.CalDayPolicyQueries = []wire.CalDayPolicyQueryRow{
		calDayPolicyQuery(wire.CalSubjectGlobal, 0, calDayWed, 5),
		calDayPolicyQuery(wire.CalSubjectOperator, 1, calDayWed, 2),
		calDayPolicyQuery(wire.CalSubjectOperator, 2, calDayWed, 1),
		calDayPolicyQuery(wire.CalSubjectMachine, 1, calDayThu, 1),
	}
	want := `policy 0 working workday eff=10000 n=true u=true set=0 [08:30,11:50) [13:30,17:30) owned=7h20m
policy 0 working holiday eff=8000 n=true u=false set=3 [d+1 08:00,d+1 12:00) owned=4h
policy 0 working workday eff=10000 n=true u=true set=2 [d+2 20:00,d+3 06:00) owned=10h
policy 0 rest weekend eff=10000 n=false u=false owned=0
policy 0 rest weekend eff=10000 n=false u=false owned=0
policy 1 working workday eff=12000 n=true u=true set=3 [08:00,12:00) owned=4h
policy 1 working holiday eff=8000 n=true u=false set=3 [d+1 08:00,d+1 12:00) owned=4h
policy 2 invalid workday eff=0 n=false u=false owned=0
policy 3 working holiday eff=8000 n=true u=false set=3 [d+1 08:00,d+1 12:00) owned=4h
tables policies=9 windows=7 owned=9 days=0 pieces=0 downtimes=0
`
	if got := calDayRender(req); got != want {
		t.Errorf("得到:\n%s期望:\n%s", got, want)
	}
	req.CalDayNeedOwned = false
	want = strings.ReplaceAll(want, " owned=7h20m", "")
	for _, owned := range []string{" owned=4h", " owned=10h", " owned=0"} {
		want = strings.ReplaceAll(want, owned, "")
	}
	want = strings.Replace(want, "owned=9", "owned=0", 1)
	if got := calDayRender(req); got != want {
		t.Errorf("不要归属工时:\n得到:\n%s期望:\n%s", got, want)
	}
}

func TestCalendarDaysProjectionGolden(t *testing.T) {
	req := calDayRequest()
	req.CalDayNeedPieces = true
	calDayProject(&req, wire.CalSubjectMachine, 0, hm(0, 0), hm(24, 0))
	calDayProject(&req, wire.CalSubjectMachine, 1, hm(0, 0), hm(24, 0))
	calDayProject(&req, wire.CalSubjectGlobal, 0, hm(66, 0), hm(84, 0))
	calDayProject(&req, wire.CalSubjectOperator, 1, hm(0, 0), hm(24, 0))
	calDayProject(&req, wire.CalSubjectOperator, 2, hm(0, 0), hm(24, 0))
	calDayProject(&req, wire.CalSubjectGlobal, 0, hm(9, 0), hm(9, 0))
	want := `day known=true pieces=2 downtimes=1 avail=5h15m/5h15m normal=5h15m/5h15m urgent=5h15m/5h15m dt=3h45m/2h5m
  piece [08:30,10:00) day=+0 eff=10000 n=true u=true prov=1
  piece [13:45,17:30) day=+0 eff=10000 n=true u=true prov=1
  downtime [10:00,13:45)
day known=true pieces=0 downtimes=1 avail=0/0 normal=0/0 urgent=0/0 dt=1h/1h
  downtime [09:00,10:00)
day known=true pieces=1 downtimes=0 avail=4h/4h normal=4h/4h urgent=4h/4h dt=0/0
  piece [d+2 20:00,d+3 00:00) day=+2 eff=10000 n=true u=true prov=0
day known=true pieces=1 downtimes=0 avail=6h/6h normal=6h/6h urgent=6h/6h dt=0/0
  piece [d+3 00:00,d+3 06:00) day=+2 eff=10000 n=true u=true prov=0
day known=true pieces=1 downtimes=0 avail=4h/4h48m normal=4h/4h48m urgent=4h/4h48m dt=0/0
  piece [08:00,12:00) day=+0 eff=12000 n=true u=true prov=4
day known=false pieces=0 downtimes=0 avail=0/0 normal=0/0 urgent=0/0 dt=0/0
day known=true pieces=0 downtimes=0 avail=0/0 normal=0/0 urgent=0/0 dt=0/0
tables policies=0 windows=0 owned=0 days=7 pieces=5 downtimes=2
`
	if got := calDayRender(req); got != want {
		t.Errorf("得到:\n%s期望:\n%s", got, want)
	}
	// 不要明细时两个计数照旧是真实值，明细表为空。
	req.CalDayNeedPieces = false
	var kept []string
	for _, line := range strings.SplitAfter(want, "\n") {
		if !strings.HasPrefix(line, "  ") {
			kept = append(kept, line)
		}
	}
	want = strings.Replace(strings.Join(kept, ""), "pieces=5 downtimes=2\n", "pieces=0 downtimes=0\n", 1)
	if got := calDayRender(req); got != want {
		t.Errorf("不要明细:\n得到:\n%s期望:\n%s", got, want)
	}
}

// TestCalendarDaysUnreadProjection：日历未读时投影查询照常应答，全部自然日未知；策略查询没有日策略可查。
func TestCalendarDaysUnreadProjection(t *testing.T) {
	req := wire.ProjectRequest{
		OutputMask:       wire.BitCalendarDays,
		MachineCount:     1,
		CalUnread:        true,
		CalMachines:      []wire.CalMachineRow{{State: wire.CalResourceMissing}},
		CalDayNeedPieces: true,
	}
	calDayProject(&req, wire.CalSubjectMachine, 0, hm(20, 0), hm(28, 0))
	want := `day known=false pieces=0 downtimes=0 avail=0/0 normal=0/0 urgent=0/0 dt=0/0
day known=false pieces=0 downtimes=0 avail=0/0 normal=0/0 urgent=0/0 dt=0/0
tables policies=0 windows=0 owned=0 days=2 pieces=0 downtimes=0
`
	if got := calDayRender(req); got != want {
		t.Errorf("得到:\n%s期望:\n%s", got, want)
	}
	req.CalDayPolicyQueries = []wire.CalDayPolicyQueryRow{calDayPolicyQuery(wire.CalSubjectGlobal, 0, 0, 1)}
	if got := calDayRender(req); got != "reject invalid_cal_day_policy_query subject=0\n" {
		t.Errorf("未读日历上的策略查询: %s", got)
	}
}

// TestCalendarDaysAdmission 逐条核对两张查询表的准入：每条规则一组“恰在界上接受 / 越界一步拒绝”，出错行报它在本表里的下标。
func TestCalendarDaysAdmission(t *testing.T) {
	policy := func(owned bool, queries ...wire.CalDayPolicyQueryRow) wire.ProjectRequest {
		req := calDayRequest()
		req.CalDayNeedOwned = owned
		req.CalDayPolicyQueries = append([]wire.CalDayPolicyQueryRow{calDayPolicyQuery(wire.CalSubjectGlobal, 0, calDayWed, 1)}, queries...)
		return req
	}
	projection := func(kind wire.CalSubjectKind, idx, window uint32) wire.ProjectRequest {
		req := calDayRequest()
		calDayProject(&req, wire.CalSubjectGlobal, 0, hm(8, 0), hm(9, 0))
		calDayProject(&req, wire.CalSubjectGlobal, 0, hm(9, 0), hm(10, 0))
		req.CalDayProjectionQueries = append(req.CalDayProjectionQueries, wire.CalDayProjectionQueryRow{Kind: kind, Idx: idx, WindowIdx: window})
		return req
	}
	first, last := calDayWed-1, calDayWed+7
	cases := []struct {
		name string
		req  wire.ProjectRequest
		want string
	}{
		{"首日恰为视界首日", policy(false, calDayPolicyQuery(wire.CalSubjectGlobal, 0, first, 1)), "ok"},
		{"首日早于视界一天", policy(false, calDayPolicyQuery(wire.CalSubjectGlobal, 0, first-1, 2)), "invalid_cal_day_policy_query 1"},
		{"末日恰为视界末日", policy(false, calDayPolicyQuery(wire.CalSubjectGlobal, 0, last-2, 3)), "ok"},
		{"末日越过视界一天", policy(false, calDayPolicyQuery(wire.CalSubjectGlobal, 0, last-2, 4)), "invalid_cal_day_policy_query 1"},
		{"要归属工时时末日恰为视界末日前一天", policy(true, calDayPolicyQuery(wire.CalSubjectGlobal, 0, last-2, 2)), "ok"},
		{"要归属工时时末日是视界末日", policy(true, calDayPolicyQuery(wire.CalSubjectGlobal, 0, last-2, 3)), "invalid_cal_day_policy_query 1"},
		{"零天", policy(false, calDayPolicyQuery(wire.CalSubjectGlobal, 0, calDayWed, 0)), "invalid_cal_day_policy_query 1"},
		{"机台下标恰为最后一台", policy(false, calDayPolicyQuery(wire.CalSubjectMachine, 1, calDayWed, 1)), "ok"},
		{"机台下标越界", policy(false, calDayPolicyQuery(wire.CalSubjectMachine, 2, calDayWed, 1)), "invalid_cal_day_policy_query 1"},
		{"人员下标恰为最后一人", policy(false, calDayPolicyQuery(wire.CalSubjectOperator, 2, calDayWed, 1)), "ok"},
		{"人员下标越界", policy(false, calDayPolicyQuery(wire.CalSubjectOperator, 3, calDayWed, 1)), "invalid_cal_day_policy_query 1"},
		{"全局主体带下标", policy(false, calDayPolicyQuery(wire.CalSubjectGlobal, 1, calDayWed, 1)), "invalid_cal_day_policy_query 1"},
		{"窗口下标恰为最后一个", projection(wire.CalSubjectOperator, 2, 1), "ok"},
		{"窗口下标越界", projection(wire.CalSubjectOperator, 2, 2), "invalid_cal_day_projection_query 2"},
		{"投影主体越界", projection(wire.CalSubjectMachine, 2, 0), "invalid_cal_day_projection_query 2"},
	}
	for _, c := range cases {
		got := "ok"
		if _, rejection, ok := Run(c.req); !ok {
			got = fmt.Sprintf("%s %d", rejectNames[rejection.Code], rejection.SubjectIdx)
		}
		if got != c.want {
			t.Errorf("%s: 得到 %s，期望 %s", c.name, got, c.want)
		}
	}
}

// TestCalendarDaysFeedOccupancy：同一帧置日历日与计划占用，占用用的是日历日对同一主体与窗口算出的已扣停机班段；
// 占用在组合帧里照常走自己的准入，资源主体越界即拒绝。
func TestCalendarDaysFeedOccupancy(t *testing.T) {
	req := calDayRequest()
	req.OutputMask |= wire.BitPlanOccupancy
	calDayProject(&req, wire.CalSubjectGlobal, 0, hm(0, 0), hm(24, 0))
	calDayProject(&req, wire.CalSubjectMachine, 0, hm(0, 0), hm(24, 0))
	req.Arrangements = []wire.ArrangementInputRow{
		{StartUs: hm(9, 0), EndUs: hm(11, 0), OpIdx: 0, HasMachine: true, MachineIdx: 0},
		{StartUs: hm(9, 30), EndUs: hm(14, 0), OpIdx: 1, HasMachine: true, MachineIdx: 0},
	}
	req.OccSources = []wire.OccSourceInputRow{{WindowIdx: 1}}
	req.OccRows = []wire.OccRowInputRow{
		{ArrangementIdx: 0, SourceIdx: 0, RowRank: 0},
		{ArrangementIdx: 1, SourceIdx: 0, RowRank: 1},
	}
	req.OccSubjects = []wire.OccSubjectInputRow{{SourceIdx: 0, ResourceIdx: 0}}
	req.OccQueries = []wire.OccQueryInputRow{{SubjectIdx: 0, LowUs: hm(0, 0), HighUs: hm(24, 0), Whole: true}}
	resp, rejection, ok := Run(req)
	if !ok {
		t.Fatalf("合法请求被拒绝 %s subject=%d", rejectNames[rejection.Code], rejection.SubjectIdx)
	}
	cell := resp.OccCells[0]
	// 许可班段 08:30-10:00、13:45-17:30（共 5h15m）：占用并集 09:00-14:00 里在班内的是 09:00-10:00 与 13:45-14:00，09:30-10:00 叠两层。
	if cell.CapUs != 5*hourUs+15*minuteUs || cell.OccupiedUs != hourUs+15*minuteUs ||
		cell.LoadUs != hourUs+45*minuteUs || cell.SpanOccupiedUs != 5*hourUs || cell.AvailExcessUs != 30*minuteUs {
		t.Errorf("得到 %+v，期望 cap=5h15m occ=1h15m load=1h45m span=5h availExcess=30m", cell)
	}
	if resp.CalDayNaturalDays[1].AvailableUs != cell.CapUs {
		t.Errorf("日历日可用时长 %d 与占用容量 %d 不一致", resp.CalDayNaturalDays[1].AvailableUs, cell.CapUs)
	}
	// 自然班表与机位容量隔离：人员 MaxMachines=3 时，日历日 AvailableUs 保持自然班时（4h），占用 CapUs 为 3*4h=12h。
	opReq := calDayRequest()
	opReq.OutputMask |= wire.BitPlanOccupancy
	opReq.CalOperators[1].MaxMachines = 3
	calDayProject(&opReq, wire.CalSubjectOperator, 1, hm(0, 0), hm(24, 0))
	opReq.OccSources = []wire.OccSourceInputRow{{WindowIdx: 0}}
	opReq.OccSubjects = []wire.OccSubjectInputRow{{SourceIdx: 0, IsOperator: true, ResourceIdx: 1}}
	opReq.OccQueries = []wire.OccQueryInputRow{{SubjectIdx: 0, LowUs: hm(0, 0), HighUs: hm(24, 0), Whole: true}}
	opResp, rejection, ok := Run(opReq)
	if !ok {
		t.Fatalf("多人机位人员组合帧被拒绝 %s subject=%d", rejectNames[rejection.Code], rejection.SubjectIdx)
	}
	if opResp.CalDayNaturalDays[0].AvailableUs != 4*hourUs || opResp.OccCells[0].CapUs != 12*hourUs {
		t.Errorf("自然日可用时长=%d（期望 4h），占用容量=%d（期望 12h）",
			opResp.CalDayNaturalDays[0].AvailableUs, opResp.OccCells[0].CapUs)
	}
	bad := req
	bad.OccSubjects = []wire.OccSubjectInputRow{{SourceIdx: 0, ResourceIdx: req.MachineCount}}
	if _, rejection, ok := Run(bad); ok || rejection.Code != wire.RejectInvalidOccSubject || rejection.SubjectIdx != 0 {
		t.Errorf("主体下标越界应报 invalid_occ_subject subject=0，得到 ok=%v %s subject=%d",
			ok, rejectNames[rejection.Code], rejection.SubjectIdx)
	}
}

// TestCalendarDaysMatchCalendar 在同一份日历上随机组合查询，逐查询直接调用日历内核与输出比对：输出按查询顺序首尾相接、
// 截断窗按 WindowCount 铺满、自然日行数等于窗口跨过的自然日数、两个计数与明细表长一致，明细开关只影响明细表。
func TestCalendarDaysMatchCalendar(t *testing.T) {
	r := splitMix{state: 20261214}
	cov := newCoverage("要归属工时", "要明细且有班段", "不要明细但有班段", "有停机明细", "有截断窗", "有未知日", "点窗口")
	for i := 0; i < 500; i++ {
		req := calDayRequest()
		req.CalDayNeedPieces, req.CalDayNeedOwned = r.intn(2) == 0, r.intn(2) == 0
		subject := func() (wire.CalSubjectKind, uint32) {
			switch r.intn(3) {
			case 0:
				return wire.CalSubjectGlobal, 0
			case 1:
				return wire.CalSubjectMachine, uint32(r.intn(2))
			}
			return wire.CalSubjectOperator, uint32(r.intn(3))
		}
		for n := r.intn(4); n > 0; n-- {
			kind, idx := subject()
			first := req.CalFirstDay + int32(r.intn(6))
			req.CalDayPolicyQueries = append(req.CalDayPolicyQueries, calDayPolicyQuery(kind, idx, first, uint32(1+r.intn(3))))
		}
		// 窗口起点落在 09-09 至 09-12 的半小时网格上（再偏 0..2µs），长度 0（点窗口）至三天，都在可查询自然日内。
		for n := r.intn(4); n > 0; n-- {
			kind, idx := subject()
			start := hm(0, 0) + int64(r.intn(4*48))*30*minuteUs + int64(r.intn(3))
			length := int64(r.intn(3*48)) * 30 * minuteUs
			if r.intn(8) == 0 {
				length = 0
			}
			calDayProject(&req, kind, idx, start, start+length)
		}
		resp, rejection, ok := Run(req)
		if !ok {
			t.Fatalf("用例 %d: 合法请求被拒绝 %s subject=%d", i, rejectNames[rejection.Code], rejection.SubjectIdx)
		}
		cal, _, _ := calendar.Admit(calendarTables(&req))
		var want wire.ProjectResponse
		for _, q := range req.CalDayPolicyQueries {
			s := calendar.Subject{Kind: q.Kind, Idx: q.Idx}
			for day := q.FirstDay; day < q.FirstDay+int32(q.DayCount); day++ {
				p := cal.Day(s, day)
				want.CalDayPolicies = append(want.CalDayPolicies, wire.CalDayPolicyRow{State: p.State, DayType: p.DayType, EffBp: p.EffBp,
					AllowNormal: p.AllowNormal, AllowUrgent: p.AllowUrgent, HasPeriodSet: p.HasPeriodSet, PeriodSet: p.PeriodSet, WindowCount: uint32(len(p.Windows))})
				for _, w := range p.Windows {
					want.CalDayPolicyWindows = append(want.CalDayPolicyWindows, wire.CalDaySpanRow{StartUs: w.StartUs, EndUs: w.EndUs})
				}
				if req.CalDayNeedOwned {
					want.CalDayOwned = append(want.CalDayOwned, wire.CalDayOwnedRow{OwnedUs: cal.Owned(s, day)})
				}
			}
		}
		days, pieces, downtimes := 0, 0, 0
		for _, q := range req.CalDayProjectionQueries {
			w := req.Windows[q.WindowIdx]
			days += calDayNaturalDayCount(w.StartUs, w.EndExclUs)
			p := cal.Project(calendar.Subject{Kind: q.Kind, Idx: q.Idx}, w.StartUs, w.EndExclUs)
			for _, d := range p.Days {
				c := d.Capacity
				want.CalDayNaturalDays = append(want.CalDayNaturalDays, wire.CalDayNaturalDayRow{Known: d.Known, PieceCount: d.PieceCount,
					DowntimeCount: d.DowntimeCount, AvailableUs: c.AvailableUs, EffectiveScaled: c.EffectiveScaled,
					NormalAvailableUs: c.NormalAvailableUs, NormalEffectiveScaled: c.NormalEffectiveScaled,
					UrgentAvailableUs: c.UrgentAvailableUs, UrgentEffectiveScaled: c.UrgentEffectiveScaled,
					DowntimeScopeUs: d.DowntimeScopeUs, DowntimeAvailableUs: d.DowntimeAvailableUs})
				pieces += int(d.PieceCount)
				downtimes += int(d.DowntimeCount)
			}
			if req.CalDayNeedPieces {
				for _, piece := range p.Pieces {
					want.CalDayPieces = append(want.CalDayPieces, wire.CalDayPieceRow{StartUs: piece.StartUs, EndUs: piece.EndUs, PolicyDay: piece.PolicyDay,
						EffBp: piece.EffBp, AllowNormal: piece.AllowNormal, AllowUrgent: piece.AllowUrgent, Provenance: piece.Provenance})
				}
				for _, d := range p.Downtimes {
					want.CalDayDowntimes = append(want.CalDayDowntimes, wire.CalDaySpanRow{StartUs: d.StartUs, EndUs: d.EndUs})
				}
			}
		}
		got := fmt.Sprintf("%v|%v|%v|%v|%v|%v", resp.CalDayPolicies, resp.CalDayPolicyWindows, resp.CalDayOwned,
			resp.CalDayNaturalDays, resp.CalDayPieces, resp.CalDayDowntimes)
		if expect := fmt.Sprintf("%v|%v|%v|%v|%v|%v", want.CalDayPolicies, want.CalDayPolicyWindows, want.CalDayOwned,
			want.CalDayNaturalDays, want.CalDayPieces, want.CalDayDowntimes); got != expect {
			t.Fatalf("用例 %d: 与逐查询直接调用不一致\n得到 %s\n期望 %s", i, got, expect)
		}
		if len(resp.CalDayNaturalDays) != days {
			t.Fatalf("用例 %d: 自然日行 %d，窗口跨过 %d 个自然日", i, len(resp.CalDayNaturalDays), days)
		}
		if req.CalDayNeedPieces && (len(resp.CalDayPieces) != pieces || len(resp.CalDayDowntimes) != downtimes) {
			t.Fatalf("用例 %d: 计数之和 %d/%d 与明细表长 %d/%d 不符", i, pieces, downtimes, len(resp.CalDayPieces), len(resp.CalDayDowntimes))
		}
		cov.add("要归属工时", req.CalDayNeedOwned && len(req.CalDayPolicyQueries) > 0)
		cov.add("要明细且有班段", req.CalDayNeedPieces && len(resp.CalDayPieces) > 0)
		cov.add("不要明细但有班段", !req.CalDayNeedPieces && pieces > 0)
		cov.add("有停机明细", len(resp.CalDayDowntimes) > 0)
		cov.add("有截断窗", len(resp.CalDayPolicyWindows) > 0)
		cov.add("有未知日", calDayHasUnknownDay(resp.CalDayNaturalDays))
		cov.add("点窗口", calDayHasPointWindow(req.Windows))
	}
	cov.requireAll(t)
}

// calDayNaturalDayCount 是窗口 [start, end) 跨过的自然日数，点窗口算一天；窗口都不早于 dayBase。
func calDayNaturalDayCount(start, end int64) int {
	day := 24 * hourUs
	first := (start - dayBase) / day
	last := first
	if end > start {
		last = (end - 1 - dayBase) / day
	}
	return int(last-first) + 1
}

func calDayHasUnknownDay(days []wire.CalDayNaturalDayRow) bool {
	for _, d := range days {
		if !d.Known {
			return true
		}
	}
	return false
}

func calDayHasPointWindow(windows []wire.WindowInputRow) bool {
	for _, w := range windows {
		if w.StartUs == w.EndExclUs {
			return true
		}
	}
	return false
}
