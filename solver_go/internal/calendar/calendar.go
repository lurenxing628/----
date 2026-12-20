// Package calendar 是 aps-solver 的整数日历内核：把一份日历上下文（全局日历、个人日历、时段集、班次档、资源状态与设备停机）
// 解析成逐策略日的日策略，再按“后一日胜出”叠出跨夜覆盖后的有效班段，给出日期键配置、按策略日归属的工时、
// 自然日投影（6 项容量与停机差集）、时刻许可判定、在许可班段上推进标准工时（Forward）与量取许可工作时长（WorkingUsBetween）。
//
// 时间一律是本地 naive 时刻的整数微秒、半开区间 [StartUs, EndUs)；日期是纪元日（1970-01-01 为 0）；效率是万分比。
// 视界 [FirstDay, LastDay] 是策略日区间：自然日 d 的班段由策略日 d-1 与 d 决定，所以可查询的自然日是 FirstDay+1..LastDay。
package calendar

import (
	"cmp"
	"sort"

	"aps/solver_go/internal/wire"
)

const (
	minuteUs         = 60_000_000
	dayUs            = 86_400_000_000
	dayMinutes       = 1440
	maxPeriods       = 8
	maxCalendarDates = 3660                 // 一次查询最多跨的自然日数，同宿主 MAX_CALENDAR_DATES：投影窗口与单次推进共用
	maxHorizonDays   = maxCalendarDates + 1 // 投影：3660 个可查询自然日再加前一日
	// maxEvalCalendarDays 是 CMD_EVALUATE 的视界日数上限，宿主 eval_frame.MAX_EVAL_HORIZON_DAYS 按同值裁视界。
	maxEvalCalendarDays = 10675
	// maxSolveCalendarDays 是 CMD_SOLVE 的视界日数上限，AdmitSolve 按它准入。班段落在 [dayStart(FirstDay), dayStart(LastDay+1))
	// 内，累计缩放工时至多 40180 × 86400×10^6 × 20000 ≈ 6.9×10^19，越过 uint64，所以工作轴的缩放前缀是 num.U128；未缩放前缀至多
	// 40180 × 86400×10^6 ≈ 3.5×10^15，int64 足够。
	maxSolveCalendarDays = 40180
	minDay               = -719163 // 0001-01-01 的前一日；视界日落在 [minDay, maxDay] 保证换算微秒不溢出
	maxDay               = 2932897 // 9999-12-31 的次日
	minEffBp             = 1
	maxEffBp             = 20000
	// FullEffBp 是满效率的万分比：缩放工时 / 产能（µs·万分比）除以它折回微秒。
	FullEffBp = 10000
	// MaxOperatorMachines 是单名人员允许配置的最大同时看机数上限。
	MaxOperatorMachines = 16

	// 桶：全局（全局主体、设备与未绑班次的人员共用）、失效班次（没有个人行的日一律 Invalid）、各班次档，最后是逐个有个人行的人员。
	globalBucket     = 0
	invalidBucket    = 1
	firstShiftBucket = 2
)

// Tables 是一次请求携带的日历上下文，由 project 从 ProjectRequest 字段组装。Unread 为真时动态日历表全空、静态机台与人员目录与计数等长。
type Tables struct {
	Unread                      bool
	FirstDay, LastDay           int32
	DefaultPeriodSet            uint32
	MachineCount, OperatorCount uint32
	PeriodSets                  []wire.CalPeriodSetRow
	Periods                     []wire.CalPeriodRow
	GlobalDays                  []wire.CalGlobalDayRow
	PersonalDays                []wire.CalPersonalDayRow
	ShiftProfiles               []wire.CalShiftProfileRow
	ShiftDays                   []wire.CalShiftDayRow
	Machines                    []wire.CalMachineRow
	Operators                   []wire.CalOperatorRow
	Downtimes                   []wire.DowntimeInputRow
}

// Subject 是日历主体：全局（Idx 为 0）、机台或人员下标。
type Subject struct {
	Kind wire.CalSubjectKind
	Idx  uint32
}

type Span struct{ StartUs, EndUs int64 }

// DayPolicy 是策略日的日期键配置：WorkMinutes 是配置分钟（班次日取全局与班次的较小者），Windows 是按 WorkMinutes
// 截断后的绝对班次窗，未做跨夜覆盖。Invalid 日只有 State。周末领域默认没有时段集（HasPeriodSet 为假、PeriodSet 为 0）。
type DayPolicy struct {
	State        wire.CalDayState
	DayType      wire.CalDayType
	WorkMinutes  uint32
	EffBp        uint16
	AllowNormal  bool
	AllowUrgent  bool
	HasPeriodSet bool
	PeriodSet    uint32
	Windows      []Span
}

// Piece 是跨夜覆盖后的一段有效班段（两类许可都关的段也在内），PolicyDay 是它所属的策略日。
type Piece struct {
	StartUs, EndUs int64
	PolicyDay      int32
	EffBp          uint16
	AllowNormal    bool
	AllowUrgent    bool
	Provenance     wire.CalProvenance
}

// Capacity：可用量单位 µs，有效量单位 µs·万分比（出口除以 HOUR_US×10000 得小时）。
type Capacity struct {
	AvailableUs, EffectiveScaled             int64
	NormalAvailableUs, NormalEffectiveScaled int64
	UrgentAvailableUs, UrgentEffectiveScaled int64
}

// NaturalDay 是查询窗口裁到自然日 Day 的一段 [StartUs, EndUs)，点窗口得一个零长日。Known 是整日完整性：主体在场（日历已读、
// 资源不缺失）且该日策略不是 Invalid（零长日恒已知）。PieceCount 与 DowntimeCount 是本日在 Projection.Pieces 与 Downtimes 里的
// 段数，未知日照实计入前一日跨入的尾段；六项容量与停机两项是整日量，只在已知日给出（停机只属机台，机台走全局日策略，在场时恒已知）。
type NaturalDay struct {
	Day                 int32
	StartUs, EndUs      int64
	Known               bool
	PieceCount          uint32
	DowntimeCount       uint32
	Capacity            Capacity
	DowntimeScopeUs     int64
	DowntimeAvailableUs int64
}

// Projection 是一个主体在一个窗口上的逐自然日投影，三项事实互相独立：Days[i].Known 是整日完整性；Pieces 是有效班段，按日顺序
// 首尾相接（各日段数见 NaturalDay），含前一日有效夜班跨入 Invalid 日的尾段，已按资源状态门控（停用资源为空）并扣除机台停机；
// Known 是可证覆盖 K（升序、互不重叠、相接合并）：已知日整段，加上 Invalid 日里按资源状态门控之前的尾段，点窗口的零长已知日
// 保留为零长段。于是任一许可的班段 ⊆ Pieces ⊆ K。Downtimes 是各日裁剪后的停机，同样按日首尾相接。
type Projection struct {
	Days      []NaturalDay
	Pieces    []Piece
	Downtimes []Span
	Known     []Span
}

// Calendar 是准入后的日历：只存准入核对过的行与轻量元数据（全局行、时段集、班次档、各桶的日策略来源、资源状态与机台停机并集），
// 各桶的日策略逐日从行推出，班段与工作轴在首次查询该桶时才展开；AdmitSolve 交出的日历已在准入时展开全部桶。
type Calendar struct {
	unread            bool
	firstDay, lastDay int32
	defaultSet        uint32
	periods           []wire.CalPeriodRow
	sets              []periodSet
	globalDays        []wire.CalGlobalDayRow
	profiles          []shiftProfile
	shiftDays         []wire.CalShiftDayRow
	buckets           []bucket
	machines          []wire.CalResourceState
	operators         []operatorRef
	downtimes         [][]Span // 每台机的停机并集（相交与首尾相接都合并），按起点升序
}

// periodSet 是时段集在 Calendar.periods 里的位置与配置分钟数。
type periodSet struct {
	first, count int
	minutes      uint32
}

// bucket 是共用一份班段的主体集合。shift 与 profile 定底：未绑班次为全局、绑班次档为该档、失效班次为失效；personal 是有个人行的
// 人员在 PersonalDays 里的连续切片（按日升序，所在日整日替换），底桶为空。
// built、pieces、invalid 与 prefixes（普通 0、急件 1 两条工作轴）是首次查询时展开的惰性缓存（AdmitSolve 在准入时全部展开）。
// Calendar 按值复制时只复制 buckets 的切片头，查询经下标取桶的指针写入同一底层数组，于是任一副本展开过的桶（含没有班段的桶）
// 其余副本都直接复用；展开之后的查询只读这些槽位。
// pieces 按时间升序、互不重叠，同策略日首尾相接的已合并；invalid 是日策略为 Invalid 的策略日位集，第 k 位是视界第 k 日（FirstDay+k）。
type bucket struct {
	shift    wire.CalShiftBinding
	profile  uint32
	personal []wire.CalPersonalDayRow
	built    bool
	pieces   []Piece
	invalid  []uint64
	prefixes [2]workPrefix
}

// invalidAt 报告已展开的桶在视界第 off 日（0 <= off <= LastDay-FirstDay）的日策略是 Invalid。
func (b *bucket) invalidAt(off int32) bool { return b.invalid[off>>6]&(1<<(off&63)) != 0 }

// dayRec 的 policy.Windows 恒为空，Day 出口按 WorkMinutes 截断后填入。
type dayRec struct {
	policy     DayPolicy
	provenance wire.CalProvenance
}

type operatorRef struct {
	state       wire.CalResourceState
	maxMachines uint8
	bucket      int
}

func dayStart(day int32) int64 { return int64(day) * dayUs }

// DayOf 是微秒时刻所在的自然日（向下取整，1970 年以前也正确）。
func DayOf(us int64) int32 {
	day := us / dayUs
	if day*dayUs > us {
		day--
	}
	return int32(day)
}

// weekday 以周一为 0。
func weekday(day int32) int64 { return ((int64(day)+3)%7 + 7) % 7 }

// appendSpan 与 appendPiece 只追加正长区间：时段截断、跨夜覆盖与停机扣减里接触与越界的结果自然被丢弃。逐日裁剪（clipDay）
// 靠游标只碰与当日有正长交集的段，直接交出裁剪结果。
func appendSpan(dst []Span, lo, hi int64) []Span {
	if lo < hi {
		dst = append(dst, Span{StartUs: lo, EndUs: hi})
	}
	return dst
}

func appendPiece(dst []Piece, p Piece, lo, hi int64) []Piece {
	if lo < hi {
		p.StartUs, p.EndUs = lo, hi
		dst = append(dst, p)
	}
	return dst
}

func pieceStart(p Piece, at int64) int { return cmp.Compare(p.StartUs, at) }

// 班段与停机段都是按时间升序、互不重叠的区间，firstEndAfter 与 clipDay 两者共用；clip 交出同一段裁到 [lo, hi) 的副本。
func (p Piece) start() int64 { return p.StartUs }
func (p Piece) end() int64   { return p.EndUs }
func (p Piece) clip(lo, hi int64) Piece {
	p.StartUs, p.EndUs = max(p.StartUs, lo), min(p.EndUs, hi)
	return p
}

func (s Span) start() int64 { return s.StartUs }
func (s Span) end() int64   { return s.EndUs }
func (s Span) clip(lo, hi int64) Span {
	return Span{StartUs: max(s.StartUs, lo), EndUs: min(s.EndUs, hi)}
}

// firstEndAfter 是有序不重叠的区间里首个终点晚于 at 的下标，没有时为 len(xs)。
func firstEndAfter[T interface{ end() int64 }](xs []T, at int64) int {
	return sort.Search(len(xs), func(i int) bool { return xs[i].end() > at })
}

// clipDay 交出有序不重叠的区间 xs 落在当日正长窗口 [lo, hi) 里的部分，并把游标推进到次日：进来时 xs[i:] 的终点都晚于 lo，
// 于是从 i 起凡起点早于 hi 的区间与当日都有正长交集；终点不晚于 hi 的整段交出，跨过 hi 的区间只交出 hi 之前的部分、
// 游标停在它上面留给次日。
func clipDay[T interface {
	start() int64
	end() int64
	clip(lo, hi int64) T
}](xs []T, i int, lo, hi int64) ([]T, int) {
	var out []T
	for ; i < len(xs) && xs[i].start() < hi; i++ {
		out = append(out, xs[i].clip(lo, hi))
		if xs[i].end() > hi {
			break
		}
	}
	return out, i
}
