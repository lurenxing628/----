// Command aps-solver 是 Python 宿主常驻的计算子进程：从 stdin 读二进制请求帧，逐帧计算后把响应帧写回 stdout。CMD_SOLVE 在
// 终帧（8 字节观测体）之前按搜索进度另写进度帧（观测体为空）。
//
// 退出码：
//   - 0：在帧边界读到合法的 CMD_SHUTDOWN，此前收到的请求都已回完响应；
//   - 70：在帧边界读到 stdin 结束（父进程已断开），或回写响应失败；计算途中也立即退出；
//   - 71：帧头不合格、帧头或请求体被截断；退出前不向 stdout 写任何字节。
package main

import (
	"bufio"
	"io"
	"os"
	"time"

	"aps/solver_go/internal/eval"
	"aps/solver_go/internal/preflight"
	"aps/solver_go/internal/project"
	"aps/solver_go/internal/search"
	"aps/solver_go/internal/wire"
)

const (
	exitParentGone = 70
	exitBadFrame   = 71
)

// request 是读帧协程交给主循环的一帧完整请求：帧头已准入（命令号是已登记的命令之一），请求体已从 stdin 全部读出。
type request struct {
	header wire.RequestHeader
	body   []byte
}

// main 按到达顺序逐帧处理：停机帧结束主循环（此前的请求都已回完），其余命令逐条列出各自的收发。帧头准入
// （wire.ParseRequestHeader）只放行已登记的命令号，这个 switch 逐个列出全部已登记命令、不设 default；新增命令时帧头准入与这里
// 一起改（cmd/aps-solver 不在 gatecheck T5 的穷举监管内，由 main_test 的各命令往返测试核对每条命令都有自己的收发）。
func main() {
	requests := make(chan request)
	go readFrames(bufio.NewReader(os.Stdin), requests)
	for req := range requests {
		started := time.Now()
		var kind wire.FrameKind
		var det []byte
		switch req.header.Command {
		case wire.CommandShutdown:
			return
		case wire.CommandPreflight:
			kind, det = answer(req.body, wire.DecodePreflightRequest, preflight.Run, wire.EncodePreflightResponse)
		case wire.CommandSolve:
			kind, det = answer(req.body, wire.DecodeSolveRequest, func(r wire.SolveRequest) (wire.SolveResponse, wire.AdmissionRejection, bool) {
				return search.Run(r, progressWriter(req.header))
			}, wire.EncodeSolveResponse)
		case wire.CommandEvaluate:
			kind, det = answer(req.body, wire.DecodeEvalRequest, eval.Run, wire.EncodeEvalResponse)
		case wire.CommandProject:
			kind, det = answer(req.body, wire.DecodeProjectRequest, project.Run, wire.EncodeProjectResponse)
		}
		obs := wire.EncodeCommandObservation(wire.CommandObservation{ElapsedUs: time.Since(started).Microseconds()})
		writeFrame(wire.EncodeResponseFrame(kind, req.header.Command, req.header.RequestSeq, det, obs))
	}
}

// progressWriter 是一次 CMD_SOLVE 的进度出口：每份进度同步写成一帧 FrameSolveProgress（回显命令号与序号、观测体为空），
// 全部在这次请求的终帧之前。
func progressWriter(h wire.RequestHeader) func(wire.SolveProgress) {
	return func(p wire.SolveProgress) {
		writeFrame(wire.EncodeResponseFrame(wire.FrameSolveProgress, h.Command, h.RequestSeq, wire.EncodeSolveProgress(p), nil))
	}
}

// writeFrame 把一帧完整响应写回 stdout；写失败说明父进程已断开，立即退出。
func writeFrame(frame []byte) {
	if _, err := os.Stdout.Write(frame); err != nil {
		os.Exit(exitParentGone)
	}
}

// readFrames 独占 stdin：每帧先读满 20 字节帧头并校验，再读满整个请求体才交给主循环，
// 所以无论主循环随后接受还是拒绝，父进程写请求体都不会因子进程不读而卡住。
// 读到停机命令就把它交给主循环并不再读 stdin：父进程随后关管道不会再触发 70，主循环回完在途响应后正常返回。
func readFrames(in *bufio.Reader, requests chan<- request) {
	var head [wire.RequestHeaderSize]byte
	for {
		if _, err := io.ReadFull(in, head[:]); err != nil {
			if err == io.EOF {
				os.Exit(exitParentGone)
			}
			os.Exit(exitBadFrame)
		}
		header, ok := wire.ParseRequestHeader(&head)
		if !ok {
			os.Exit(exitBadFrame)
		}
		if header.Command == wire.CommandShutdown {
			requests <- request{header: header}
			return
		}
		body := make([]byte, header.BodyLen)
		if _, err := io.ReadFull(in, body); err != nil {
			os.Exit(exitBadFrame)
		}
		requests <- request{header: header, body: body}
	}
}

// answer 是各命令共用的收发写法：请求体解不开（长度不符、越界枚举字节等）回 RejectMalformedBody 拒绝帧，准入不过回
// 计算给出的拒绝帧，否则回结果帧。
func answer[Req, Resp any](
	body []byte,
	decode func([]byte) (Req, bool),
	run func(Req) (Resp, wire.AdmissionRejection, bool),
	encode func(Resp) []byte,
) (wire.FrameKind, []byte) {
	req, ok := decode(body)
	if !ok {
		return wire.FrameAdmissionRejected, wire.EncodeAdmissionRejection(wire.AdmissionRejection{Code: wire.RejectMalformedBody})
	}
	resp, rejection, ok := run(req)
	if !ok {
		return wire.FrameAdmissionRejected, wire.EncodeAdmissionRejection(rejection)
	}
	return wire.FrameOK, encode(resp)
}
