package project

import (
	"aps/solver_go/internal/calendar"
	"aps/solver_go/internal/wire"
)

// 日历日（BitCalendarDays）有两张查询表。策略查询逐日给出主体的日期键配置口径（calendar.Day），CalDayNeedOwned 时再逐日附上
// 归属工时（calendar.Owned）；投影查询给出主体在一个窗口上逐自然日的投影（calendar.Project）。输出按查询顺序首尾相接：
// 策略行按日升序、截断窗按 WindowCount 铺满 CalDayPolicyWindows；自然日行的两个计数恒为真实值，班段与停机明细只在
// CalDayNeedPieces 时输出。投影取自帧级缓存，行约束与占用读到的是同一份投影。

// admitCalendarDays 核对两张查询表：主体在目录内，策略查询的日落在日历视界内（要归属工时时末日还须早于视界末日，Owned 要读次日），
// 投影查询引用的窗口存在。日历未读时没有策略可查。窗口本身由组合帧准入核过。
func admitCalendarDays(req *wire.ProjectRequest, cal calendar.Calendar) (wire.AdmissionRejection, bool) {
	lastDay := int64(req.CalLastDay)
	if req.CalDayNeedOwned {
		lastDay--
	}
	for i, q := range req.CalDayPolicyQueries {
		if cal.Unread() || !cal.ValidSubject(q.Kind, q.Idx) || q.DayCount == 0 || q.FirstDay < req.CalFirstDay ||
			int64(q.FirstDay)+int64(q.DayCount)-1 > lastDay {
			return wire.AdmissionRejection{Code: wire.RejectInvalidCalDayPolicyQuery, SubjectIdx: uint32(i)}, false
		}
	}
	for i, q := range req.CalDayProjectionQueries {
		if !cal.ValidSubject(q.Kind, q.Idx) || q.WindowIdx >= uint32(len(req.Windows)) {
			return wire.AdmissionRejection{Code: wire.RejectInvalidCalDayProjectionQuery, SubjectIdx: uint32(i)}, false
		}
	}
	return wire.AdmissionRejection{}, true
}

// calendarDays 写日历日的全部输出。
func calendarDays(req *wire.ProjectRequest, cal calendar.Calendar, projections *frameProjections, resp *wire.ProjectResponse) {
	for _, q := range req.CalDayPolicyQueries {
		s := calendar.Subject{Kind: q.Kind, Idx: q.Idx}
		for day := q.FirstDay; day < q.FirstDay+int32(q.DayCount); day++ {
			p := cal.Day(s, day)
			resp.CalDayPolicies = append(resp.CalDayPolicies, wire.CalDayPolicyRow{
				State: p.State, DayType: p.DayType, EffBp: p.EffBp, AllowNormal: p.AllowNormal, AllowUrgent: p.AllowUrgent,
				HasPeriodSet: p.HasPeriodSet, PeriodSet: p.PeriodSet, WindowCount: uint32(len(p.Windows)),
			})
			for _, w := range p.Windows {
				resp.CalDayPolicyWindows = append(resp.CalDayPolicyWindows, wire.CalDaySpanRow{StartUs: w.StartUs, EndUs: w.EndUs})
			}
			if req.CalDayNeedOwned {
				resp.CalDayOwned = append(resp.CalDayOwned, wire.CalDayOwnedRow{OwnedUs: cal.Owned(s, day)})
			}
		}
	}
	for _, q := range req.CalDayProjectionQueries {
		p := projections.get(calendar.Subject{Kind: q.Kind, Idx: q.Idx}, q.WindowIdx)
		for _, d := range p.Days {
			c := d.Capacity
			resp.CalDayNaturalDays = append(resp.CalDayNaturalDays, wire.CalDayNaturalDayRow{
				Known: d.Known, PieceCount: d.PieceCount, DowntimeCount: d.DowntimeCount,
				AvailableUs: c.AvailableUs, EffectiveScaled: c.EffectiveScaled,
				NormalAvailableUs: c.NormalAvailableUs, NormalEffectiveScaled: c.NormalEffectiveScaled,
				UrgentAvailableUs: c.UrgentAvailableUs, UrgentEffectiveScaled: c.UrgentEffectiveScaled,
				DowntimeScopeUs: d.DowntimeScopeUs, DowntimeAvailableUs: d.DowntimeAvailableUs,
			})
		}
		if req.CalDayNeedPieces {
			for _, piece := range p.Pieces {
				resp.CalDayPieces = append(resp.CalDayPieces, wire.CalDayPieceRow{
					StartUs: piece.StartUs, EndUs: piece.EndUs, PolicyDay: piece.PolicyDay, EffBp: piece.EffBp,
					AllowNormal: piece.AllowNormal, AllowUrgent: piece.AllowUrgent, Provenance: piece.Provenance,
				})
			}
			for _, d := range p.Downtimes {
				resp.CalDayDowntimes = append(resp.CalDayDowntimes, wire.CalDaySpanRow{StartUs: d.StartUs, EndUs: d.EndUs})
			}
		}
	}
}
