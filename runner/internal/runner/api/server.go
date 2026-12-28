package api

import (
	"context"
	"errors"
	"net/http"
	_ "net/http/pprof"
	"sync"
	"time"

	"github.com/dstackai/dstack/runner/internal/common/api"
	"github.com/dstackai/dstack/runner/internal/common/log"
	"github.com/dstackai/dstack/runner/internal/runner/executor"
	"github.com/dstackai/dstack/runner/internal/runner/metrics"
)

type Server struct {
	srv *http.Server

	shutdownCh   chan interface{} // server closes this chan on shutdown
	jobBarrierCh chan interface{} // only server listens on this chan
	pullDoneCh   chan interface{} // Closed then /api/pull gave everything
	pullDoneOnce sync.Once
	// /api/stop has been called, see pullGetHandler. Guarded by the executor lock
	stopRequested bool

	// /logs_ws streams the shutdown waits for, see trackWsStream
	wsStreamsMu      sync.Mutex
	wsStreams        int
	wsStreamsWaiting bool             // the shutdown has begun waiting, later streams are not counted
	wsStreamsDoneCh  chan interface{} // closed once waiting and no counted stream is left

	startWaitDuration time.Duration
	logsWaitDuration  time.Duration
	// How long a /logs_ws client may take to accept a message before it is dropped. Long enough
	// for a live client on a congested link: dropping one ends `dstack apply` with a lost
	// connection, while the run goes on.
	wsWriteTimeout time.Duration

	executor  executor.Executor
	cancelRun context.CancelFunc

	metricsCollector *metrics.MetricsCollector

	version string
}

func NewServer(ctx context.Context, address string, version string, ex executor.Executor) (*Server, error) {
	r := api.NewRouter()

	metricsCollector, err := metrics.NewMetricsCollector(ctx)
	if err != nil {
		log.Warning(ctx, "Metrics collector is not available", "err", err)
	}

	s := &Server{
		srv: &http.Server{
			Addr:    address,
			Handler: r,
		},

		shutdownCh:   make(chan interface{}),
		jobBarrierCh: make(chan interface{}),
		pullDoneCh:   make(chan interface{}),

		wsStreamsDoneCh: make(chan interface{}),

		startWaitDuration: 5 * time.Minute,
		logsWaitDuration:  5 * time.Minute,
		wsWriteTimeout:    30 * time.Second,

		executor: ex,

		metricsCollector: metricsCollector,

		version: version,
	}
	r.AddHandler("GET", "/api/healthcheck", s.healthcheckGetHandler)
	r.AddHandler("GET", "/api/metrics", s.jobSubmissionScoped(s.metricsGetHandler))
	r.AddHandler("POST", "/api/submit", s.submitPostHandler)
	r.AddHandler("POST", "/api/upload_archive", s.uploadArchivePostHandler)
	r.AddHandler("POST", "/api/upload_code", s.uploadCodePostHandler)
	r.AddHandler("POST", "/api/run", s.runPostHandler)
	r.AddHandler("GET", "/api/pull", s.jobSubmissionScoped(s.pullGetHandler))
	r.AddHandler("POST", "/api/stop", s.jobSubmissionScoped(s.stopPostHandler))
	r.AddHandler("GET", "/logs_ws", s.logsWsGetHandler)
	return s, nil
}

func (s *Server) Run(ctx context.Context) error {
	go func() {
		if err := s.srv.ListenAndServe(); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Error(ctx, "Server failed", "err", err)
		}
	}()
	defer func() { _ = s.srv.Shutdown(ctx) }()

	select {
	case <-s.jobBarrierCh: // job started
	case <-time.After(s.startWaitDuration):
		log.Error(ctx, "Job didn't start in time, shutting down")
		return errors.New("no job submitted")
	case <-ctx.Done():
		log.Error(ctx, "Received interrupt signal, shutting down")
		return ctx.Err()
	}

	// todo timeout on code and run

	select {
	case <-s.jobBarrierCh:
		log.Info(ctx, "Job finished, shutting down")
	case <-ctx.Done():
		log.Error(ctx, "Received interrupt signal, shutting down")
		s.stop(executor.DefaultStopDuration)
	}
	close(s.shutdownCh)

	logsToWait := []struct {
		ch   <-chan interface{}
		name string
	}{
		{s.pullDoneCh, "/api/pull"},
		{s.wsStreamsDone(), "/logs_ws"},
	}
	waitLogsDone := time.After(s.logsWaitDuration)
loop:
	for _, ch := range logsToWait {
		select {
		case <-ch.ch:
			log.Info(ctx, "Logs streaming finished", "endpoint", ch.name)
		case <-waitLogsDone:
			log.Error(ctx, "Logs streaming didn't finish in time")
			break loop // break the loop, not the select
		}
	}

	return nil
}

// closePullDone reports that /api/pull has served the final logs.
//
// More than one request may observe the WaitLogsFinished state: the state is set as soon as
// the job is asked to stop, while the server keeps serving until the executor returns, which
// may take arbitrarily long if the job leaves processes behind. Closing must be idempotent.
func (s *Server) closePullDone() {
	s.pullDoneOnce.Do(func() { close(s.pullDoneCh) })
}

// trackWsStream counts a /logs_ws stream in, so that the shutdown waits for it to send the
// final logs. The returned function counts the stream out and must be called once it ends.
//
// Any number of clients may be attached at once -- `dstack apply` in one terminal and
// `dstack attach` in another -- and the shutdown waits for each of them. With none attached,
// there is nothing to wait for.
//
// A stream that starts after the shutdown has begun waiting is served but not counted: the
// wait is only there for clients that were already attached when the job finished, and once
// the count has dropped to zero the wait is over and cannot be extended.
func (s *Server) trackWsStream() (release func()) {
	s.wsStreamsMu.Lock()
	defer s.wsStreamsMu.Unlock()
	if s.wsStreamsWaiting {
		return func() {}
	}
	s.wsStreams++
	return func() {
		s.wsStreamsMu.Lock()
		defer s.wsStreamsMu.Unlock()
		s.wsStreams--
		if s.wsStreamsWaiting && s.wsStreams == 0 {
			close(s.wsStreamsDoneCh)
		}
	}
}

// wsStreamsDone starts the shutdown's wait for /logs_ws streams. It returns a channel that is
// closed once every counted stream has ended, right away if there is none. Call it only once.
func (s *Server) wsStreamsDone() <-chan interface{} {
	s.wsStreamsMu.Lock()
	defer s.wsStreamsMu.Unlock()
	s.wsStreamsWaiting = true
	if s.wsStreams == 0 {
		close(s.wsStreamsDoneCh)
	}
	return s.wsStreamsDoneCh
}

// stop asks the job to stop. The runner state is deliberately left alone: the executor sets
// WaitLogsFinished when it has actually finished, and that is what tells /api/pull the state
// it serves is final. Setting it here would mark a pull served while the job is still stopping
// as the final one, and the runner would exit without ever handing over the job's real state.
//
// stopDuration is how long the job has to exit before it is killed, see
// executor.SetStopDuration.
func (s *Server) stop(stopDuration time.Duration) {
	s.executor.Lock()
	defer s.executor.Unlock()
	if s.executor.GetRunnerState() == executor.ServeLogs {
		s.executor.SetStopDuration(stopDuration)
		s.cancelRun()
	}
}
