package api

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/gorilla/websocket"
	"github.com/stretchr/testify/require"

	"github.com/dstackai/dstack/runner/internal/common/types"
	"github.com/dstackai/dstack/runner/internal/runner/executor"
	"github.com/dstackai/dstack/runner/internal/runner/schemas"
)

// fakeExecutor implements executor.Executor with the minimum needed to drive the handlers.
type fakeExecutor struct {
	mu              sync.RWMutex
	state           string
	jobSubmissionId string
	lastUpdated     int64
	wsLogs          []schemas.LogEvent
	stopDuration    time.Duration
}

func (e *fakeExecutor) SetJob(schemas.SubmitBody)                {}
func (e *fakeExecutor) WriteFileArchive(string, io.Reader) error { return nil }
func (e *fakeExecutor) WriteRepoBlob(io.Reader) error            { return nil }
func (e *fakeExecutor) Setup(context.Context) error              { return nil }
func (e *fakeExecutor) JobInfo() (string, string)                { return "", "" }
func (e *fakeExecutor) Run(context.Context) error                { return nil }
func (e *fakeExecutor) Finalize(context.Context)                 {}

func (e *fakeExecutor) GetHistory(int64) *schemas.PullResponse {
	return &schemas.PullResponse{LastUpdated: e.lastUpdated}
}
func (e *fakeExecutor) GetJobWsLogsHistory() []schemas.LogEvent { return e.wsLogs }

func (e *fakeExecutor) GetRunnerState() string      { return e.state }
func (e *fakeExecutor) SetRunnerState(state string) { e.state = state }
func (e *fakeExecutor) GetJobSubmissionId() string  { return e.jobSubmissionId }

func (e *fakeExecutor) SetStopDuration(d time.Duration) { e.stopDuration = d }

func (e *fakeExecutor) SetJobState(context.Context, schemas.JobState) {}
func (e *fakeExecutor) SetJobStateWithTerminationReason(
	context.Context, schemas.JobState, types.TerminationReason, string,
) {
}

func (e *fakeExecutor) Lock()    { e.mu.Lock() }
func (e *fakeExecutor) Unlock()  { e.mu.Unlock() }
func (e *fakeExecutor) RLock()   { e.mu.RLock() }
func (e *fakeExecutor) RUnlock() { e.mu.RUnlock() }

func newTestServer(t *testing.T, state string) *Server {
	t.Helper()
	s, err := NewServer(t.Context(), "localhost:0", "test", &fakeExecutor{state: state})
	require.NoError(t, err)
	return s
}

func pull(t *testing.T, s *Server) {
	t.Helper()
	pullAfter(t, s, 0)
}

func pullAfter(t *testing.T, s *Server, timestamp int64) {
	t.Helper()
	_, err := s.pullGetHandler(
		httptest.NewRecorder(),
		httptest.NewRequest(http.MethodGet, fmt.Sprintf("/api/pull?timestamp=%d", timestamp), nil),
	)
	require.NoError(t, err)
}

// The runner enters WaitLogsFinished as soon as the job is asked to stop, but keeps serving
// until the executor returns, which never happens while the job holds the pty open. The dstack
// server goes on polling, so several pulls observe the state.
func TestPullGetHandler_RepeatedFinalPulls(t *testing.T) {
	s := newTestServer(t, executor.WaitLogsFinished)

	for range 3 {
		pull(t, s)
	}

	select {
	case <-s.pullDoneCh:
	default:
		t.Fatal("pullDoneCh must be closed after a pull for what comes after the final state")
	}
}

// The handler takes only a read lock, so pulls can observe the state concurrently.
func TestPullGetHandler_ConcurrentFinalPulls(t *testing.T) {
	s := newTestServer(t, executor.WaitLogsFinished)

	var wg sync.WaitGroup
	for range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			pull(t, s)
		}()
	}
	wg.Wait()

	select {
	case <-s.pullDoneCh:
	default:
		t.Fatal("pullDoneCh must be closed after a pull for what comes after the final state")
	}
}

// The answer with the final state may get lost on its way to the dstack server, which then
// repeats the pull. Exiting right after that answer would leave no one to repeat the pull to,
// and the job would end as unreachable.
func TestPullGetHandler_LostFinalAnswerKeepsPullDoneOpen(t *testing.T) {
	s := newTestServer(t, executor.WaitLogsFinished)
	s.executor.(*fakeExecutor).lastUpdated = 2

	for range 2 { // the first answer is lost, the dstack server asks for the same again
		pullAfter(t, s, 1)
		select {
		case <-s.pullDoneCh:
			t.Fatal("pullDoneCh must stay open until a pull asks for what comes after the final state")
		default:
		}
	}

	pullAfter(t, s, 2)
	select {
	case <-s.pullDoneCh:
	default:
		t.Fatal("pullDoneCh must be closed after a pull for what comes after the final state")
	}
}

func TestPullGetHandler_NotFinishedKeepsPullDoneOpen(t *testing.T) {
	s := newTestServer(t, executor.ServeLogs)

	pull(t, s)

	select {
	case <-s.pullDoneCh:
		t.Fatal("pullDoneCh must stay open while the executor still serves logs")
	default:
	}
}

// Most jobs finish with no client attached. The shutdown must not then sit out the whole
// logsWaitDuration waiting for a stream that does not exist.
func TestWsStreamsDone_NoStreams(t *testing.T) {
	s := newTestServer(t, executor.WaitLogsFinished)

	requireWsStreamsDone(t, s.wsStreamsDone())
}

// The first stream to end must not release the wait while another client is still being sent
// the final logs.
func TestWsStreamsDone_WaitsForEveryStream(t *testing.T) {
	s := newTestServer(t, executor.WaitLogsFinished)
	releaseFirst := s.trackWsStream()
	releaseSecond := s.trackWsStream()
	done := s.wsStreamsDone()

	releaseFirst()
	requireWsStreamsWaiting(t, done)

	releaseSecond()
	requireWsStreamsDone(t, done)
}

// Two attached clients -- `dstack apply` in one terminal and `dstack attach` in another --
// each open their own /logs_ws stream. Both are counted, and both are counted out once they
// have drained after shutdown. streamJobLogs runs in a bare goroutine, so a panic in it, such
// as counting a stream out twice, would take down the whole runner.
func TestLogsWs_ShutdownWaitsForAttachedClients(t *testing.T) {
	s := newTestServer(t, executor.ServeLogs)
	httpSrv := httptest.NewServer(s.srv.Handler)
	defer httpSrv.Close()

	wsURL := "ws" + strings.TrimPrefix(httpSrv.URL, "http") + "/logs_ws"
	for range 2 {
		conn, _, err := websocket.DefaultDialer.Dial(wsURL, nil)
		require.NoError(t, err)
		defer func() { _ = conn.Close() }()
	}
	done := s.wsStreamsDone()

	// A stream whose client stays connected does not end before the shutdown.
	requireWsStreamsWaiting(t, done)

	close(s.shutdownCh)
	requireWsStreamsDone(t, done)
}

// A client that has stopped reading -- its network went away without the connection being
// closed -- must be dropped rather than block its stream, and with it the executor lock and the
// shutdown, until sshd gives up on the session. The deadline is on the socket, so only a real
// connection whose buffers have filled up exercises it, at the cost of the deadline itself.
func TestLogsWs_DropsClientThatStopsReading(t *testing.T) {
	s := newTestServer(t, executor.ServeLogs)
	s.wsWriteTimeout = 50 * time.Millisecond
	// Far more than the loopback socket buffers take in. The events share one message, so the
	// test only allocates that much.
	message := make([]byte, 1<<20)
	ex := s.executor.(*fakeExecutor)
	for range 64 {
		ex.wsLogs = append(ex.wsLogs, schemas.LogEvent{Message: message})
	}
	httpSrv := httptest.NewServer(s.srv.Handler)
	defer httpSrv.Close()

	wsURL := "ws" + strings.TrimPrefix(httpSrv.URL, "http") + "/logs_ws"
	conn, _, err := websocket.DefaultDialer.Dial(wsURL, nil)
	require.NoError(t, err)
	defer func() { _ = conn.Close() }()
	// The client never reads.

	requireWsStreamsDone(t, s.wsStreamsDone())
}

func requireWsStreamsWaiting(t *testing.T, done <-chan interface{}) {
	t.Helper()
	select {
	case <-done:
		t.Fatal("the wait for /logs_ws streams must last while a counted stream is open")
	default:
	}
}

func requireWsStreamsDone(t *testing.T, done <-chan interface{}) {
	t.Helper()
	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("the wait for /logs_ws streams must end once every counted stream has ended")
	}
}

// /api/stop must not turn the next pull into the final one. The job is still stopping -- the
// runner gives it the stop duration before the command is killed -- and the state it will
// report does not exist yet. Treating that pull as final lets the runner exit before handing the state
// over, and the server ends the job as unreachable instead.
func TestStop_DoesNotMarkLogsFinished(t *testing.T) {
	s := newTestServer(t, executor.ServeLogs)
	s.cancelRun = func() {} // set by runPostHandler in production
	// The final state has not been pulled yet, and after /api/stop no pull asks beyond it
	s.executor.(*fakeExecutor).lastUpdated = 1

	_, err := s.stopPostHandler(
		httptest.NewRecorder(),
		httptest.NewRequest(http.MethodPost, "/api/stop", nil),
	)
	require.NoError(t, err)
	pull(t, s)

	select {
	case <-s.pullDoneCh:
		t.Fatal("pullDoneCh must stay open while the job is still stopping")
	default:
	}

	// The executor finishes and records the terminal job state.
	s.executor.Lock()
	s.executor.SetRunnerState(executor.WaitLogsFinished)
	s.executor.Unlock()
	pull(t, s)

	select {
	case <-s.pullDoneCh:
	default:
		t.Fatal("the first pull after the executor finished must be the final one")
	}
}

// /api/stop has a side effect, so the runner itself must refuse a request meant for another job:
// the backend may have restarted the container, or given the job's address to another one.
func TestStop_JobSubmissionScoped(t *testing.T) {
	cases := []struct {
		name    string
		query   string
		status  int
		stopped bool
	}{
		{"same job", "?job_submission_id=job-1", http.StatusOK, true},
		{"another job", "?job_submission_id=job-2", http.StatusConflict, false},
		// Old servers do not send the ID
		{"not sent", "", http.StatusOK, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			s := newTestServer(t, executor.ServeLogs)
			s.executor.(*fakeExecutor).jobSubmissionId = "job-1"
			stopped := false
			s.cancelRun = func() { stopped = true }

			rec := httptest.NewRecorder()
			s.srv.Handler.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/api/stop"+tc.query, nil))

			require.Equal(t, tc.status, rec.Code)
			require.Equal(t, tc.stopped, stopped)
		})
	}
}

// The server says how long the job has to exit. Servers that predate `stop_duration` don't, and
// their jobs keep the default.
func TestStop_StopDuration(t *testing.T) {
	cases := []struct {
		name         string
		query        string
		status       int
		stopDuration time.Duration
	}{
		{"seconds", "?stop_duration=60", http.StatusOK, time.Minute},
		{"zero", "?stop_duration=0", http.StatusOK, 0},
		{"off", "?stop_duration=off", http.StatusOK, executor.UnlimitedStopDuration},
		{"not sent", "", http.StatusOK, executor.DefaultStopDuration},
		{"negative", "?stop_duration=-1", http.StatusBadRequest, 0},
		{"not a number", "?stop_duration=1m", http.StatusBadRequest, 0},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			s := newTestServer(t, executor.ServeLogs)
			stopped := false
			s.cancelRun = func() { stopped = true }

			rec := httptest.NewRecorder()
			s.srv.Handler.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/api/stop"+tc.query, nil))

			require.Equal(t, tc.status, rec.Code)
			require.Equal(t, tc.status == http.StatusOK, stopped)
			require.Equal(t, tc.stopDuration, s.executor.(*fakeExecutor).stopDuration)
		})
	}
}

// A runner restarted along with its container has no job, and must not pass for the runner the
// job was submitted to.
func TestJobSubmissionScoped_NoJobSubmitted(t *testing.T) {
	s := newTestServer(t, executor.WaitSubmit)
	for _, endpoint := range []struct{ method, path string }{
		{http.MethodGet, "/api/pull"},
		{http.MethodGet, "/api/metrics"},
		{http.MethodPost, "/api/stop"},
	} {
		rec := httptest.NewRecorder()
		s.srv.Handler.ServeHTTP(
			rec, httptest.NewRequest(endpoint.method, endpoint.path+"?job_submission_id=job-1", nil),
		)
		require.Equal(t, http.StatusConflict, rec.Code, endpoint.path)
		require.Equal(t, "no job submitted\n", rec.Body.String(), endpoint.path)
	}
}
