package api

import (
	"context"
	"errors"
	"fmt"
	"io"
	"math"
	"mime"
	"mime/multipart"
	"net/http"
	"net/url"
	"strconv"
	"time"

	"github.com/dstackai/dstack/runner/internal/common/api"
	"github.com/dstackai/dstack/runner/internal/common/log"
	"github.com/dstackai/dstack/runner/internal/runner/executor"
	"github.com/dstackai/dstack/runner/internal/runner/schemas"
)

// TODO: set some reasonable value; (optional) make configurable
const maxBodySize = math.MaxInt64

func (s *Server) healthcheckGetHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	return &schemas.HealthcheckResponse{
		Service: "dstack-runner",
		Version: s.version,
	}, nil
}

func (s *Server) metricsGetHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	if s.metricsCollector == nil {
		return nil, &api.Error{Status: http.StatusNotFound, Msg: "Metrics collector is not available"}
	}
	metrics, err := s.metricsCollector.GetSystemMetrics(r.Context())
	if err != nil {
		return nil, &api.Error{Status: http.StatusInternalServerError, Err: err}
	}
	return metrics, nil
}

// submitPostHandler must be called first
// It's safe to call it more than once
func (s *Server) submitPostHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	s.executor.Lock()
	defer s.executor.Unlock()
	state := s.executor.GetRunnerState()
	if state == executor.WaitRun {
		log.Warning(r.Context(), "Job already submitted, submitting again", "current_state", state)
	} else if state != executor.WaitSubmit {
		log.Warning(r.Context(), "Executor doesn't wait submit", "current_state", state)
		return nil, &api.Error{Status: http.StatusConflict}
	}

	var body schemas.SubmitBody
	if err := api.DecodeJSONBody(w, r, &body, true); err != nil {
		log.Error(r.Context(), "Failed to decode submit body", "err", err)
		return nil, err
	}

	s.executor.SetJob(body)
	s.executor.SetRunnerState(executor.WaitRun)

	return nil, nil
}

// If uploadArchivePostHandler is called, it must be called after submitPostHandler and before runPostHandler
// It's safe to call it more than once with the same archive
func (s *Server) uploadArchivePostHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	s.executor.Lock()
	defer s.executor.Unlock()
	if s.executor.GetRunnerState() != executor.WaitRun {
		return nil, &api.Error{Status: http.StatusConflict}
	}

	contentType := r.Header.Get("Content-Type")
	if contentType == "" {
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: "missing content-type header"}
	}
	mediaType, params, err := mime.ParseMediaType(contentType)
	if err != nil {
		return nil, fmt.Errorf("parse request content-type: %w", err)
	}
	if mediaType != "multipart/form-data" {
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: fmt.Sprintf("multipart/form-data expected, got %s", mediaType)}
	}
	boundary := params["boundary"]
	if boundary == "" {
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: "missing boundary"}
	}

	r.Body = http.MaxBytesReader(w, r.Body, maxBodySize)
	formReader := multipart.NewReader(r.Body, boundary)
	part, err := formReader.NextPart()
	if err != nil {
		if errors.Is(err, io.EOF) {
			return nil, &api.Error{Status: http.StatusBadRequest, Msg: "empty form"}
		}
		if isMaxBytesError(err) {
			return nil, &api.Error{Status: http.StatusRequestEntityTooLarge}
		}
		return nil, fmt.Errorf("read multipart form: %w", err)
	}
	defer func() { _ = part.Close() }()

	fieldName := part.FormName()
	if fieldName == "" {
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: "missing field name"}
	}
	if fieldName != "archive" {
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: fmt.Sprintf("unexpected field %s", fieldName)}
	}
	archiveId := part.FileName()
	if archiveId == "" {
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: "missing file name"}
	}
	if err := s.executor.WriteFileArchive(archiveId, part); err != nil {
		if isMaxBytesError(err) {
			return nil, &api.Error{Status: http.StatusRequestEntityTooLarge}
		}
		return nil, fmt.Errorf("write file archive: %w", err)
	}
	if _, err := formReader.NextPart(); !errors.Is(err, io.EOF) {
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: "extra form field(s)"}
	}

	return nil, nil
}

// If uploadCodePostHandler is called, it must be called after submitPostHandler and before runPostHandler
// It's safe to call it more than once
func (s *Server) uploadCodePostHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	s.executor.Lock()
	defer s.executor.Unlock()
	if s.executor.GetRunnerState() != executor.WaitRun {
		return nil, &api.Error{Status: http.StatusConflict}
	}

	r.Body = http.MaxBytesReader(w, r.Body, maxBodySize)

	if err := s.executor.WriteRepoBlob(r.Body); err != nil {
		if isMaxBytesError(err) {
			return nil, &api.Error{Status: http.StatusRequestEntityTooLarge}
		}
		return nil, fmt.Errorf("copy request body: %w", err)
	}

	return nil, nil
}

func (s *Server) runPostHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	s.executor.Lock()
	if s.executor.GetRunnerState() != executor.WaitRun {
		s.executor.Unlock()
		return nil, &api.Error{Status: http.StatusConflict}
	}
	s.executor.SetRunnerState(executor.ServeLogs)
	s.jobBarrierCh <- nil // notify server that job started
	s.executor.Unlock()

	var runCtx context.Context
	runCtx, s.cancelRun = context.WithCancel(context.Background())
	err := s.executor.Setup(runCtx)
	go func() {
		// The server waits on jobBarrierCh to start shutting down, so it must be notified even
		// when there is no job to run. Finalize() runs first: the server goes on to wait for a
		// final /api/pull, which is only served once the executor reports its state as final.
		defer func() { s.jobBarrierCh <- nil }() // notify server that job finished
		defer s.executor.Finalize(runCtx)        // a safeguard, Setup and Run finalize themselves
		if err != nil {
			return
		}
		_ = s.executor.Run(runCtx) // INFO: all errors are handled inside the Run()
	}()

	if err != nil {
		// Setup has recorded the failure as a job state, and that state and the logs reach the
		// server through /api/pull. Reporting the error here would instead be seen as the
		// runner not accepting the job submission, losing the real termination reason.
		//nolint:nilerr
		return nil, nil
	}
	username, workingDir := s.executor.JobInfo()
	return &schemas.JobInfoResponse{
		Username:   username,
		WorkingDir: workingDir,
	}, nil
}

func (s *Server) pullGetHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	s.executor.RLock()
	defer s.executor.RUnlock()
	timestamp := int64(0)
	if r.URL.Query().Has("timestamp") {
		var err error
		timestamp, err = strconv.ParseInt(r.URL.Query().Get("timestamp"), 10, 64)
		if err != nil {
			return nil, &api.Error{Status: http.StatusBadRequest}
		}
	}

	history := s.executor.GetHistory(timestamp)
	if s.executor.GetRunnerState() == executor.WaitLogsFinished {
		// The answer with the final state and logs may get lost on its way: if there is no shim,
		// it goes through this container's sshd, which does not outlive the runner. So they
		// count as handed over only when the dstack server asks for what comes after them. Until
		// then, it repeats the pull. After /api/stop, it pulls until the logs are drained and no
		// more, so no such request would come.
		if s.stopRequested || timestamp >= history.LastUpdated {
			s.closePullDone()
		}
	}
	return history, nil
}

func (s *Server) stopPostHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	stopDuration, err := parseStopDuration(r.URL.Query())
	if err != nil {
		return nil, &api.Error{Status: http.StatusBadRequest, Err: err}
	}
	s.executor.Lock()
	s.stopRequested = true
	s.executor.Unlock()
	s.stop(stopDuration)
	return nil, nil
}

// parseStopDuration reads the `stop_duration` query parameter: whole seconds, or `off` for no
// limit. Servers that predate it don't send it, and their jobs get the default.
func parseStopDuration(query url.Values) (time.Duration, error) {
	if !query.Has("stop_duration") {
		return executor.DefaultStopDuration, nil
	}
	value := query.Get("stop_duration")
	if value == "off" {
		return executor.UnlimitedStopDuration, nil
	}
	// 32 bits keep any value well within time.Duration's range
	seconds, err := strconv.ParseUint(value, 10, 32)
	if err != nil {
		return 0, fmt.Errorf("invalid stop_duration %q: %w", value, err)
	}
	return time.Duration(seconds) * time.Second, nil
}

// jobSubmissionScoped refuses a request meant for another job submission than the runner's own,
// or for any if the runner has none. The backend may have restarted the container, starting the
// runner anew, or given the job's address to another container. Either way, the runner the job
// was submitted to is gone, and the server must not take this one for it. Old servers do not
// send the ID, and their requests are served as before.
//
// The lock is not held through the handler, so the job submission may change in between. It is
// only set by /api/submit, which is refused once the job is run, and before that the scoped
// endpoints have no job to act on.
func (s *Server) jobSubmissionScoped(
	handler func(http.ResponseWriter, *http.Request) (interface{}, error),
) func(http.ResponseWriter, *http.Request) (interface{}, error) {
	return func(w http.ResponseWriter, r *http.Request) (interface{}, error) {
		query := r.URL.Query()
		if !query.Has("job_submission_id") {
			return handler(w, r)
		}
		s.executor.RLock()
		actual := s.executor.GetJobSubmissionId()
		s.executor.RUnlock()
		if query.Get("job_submission_id") != actual {
			msg := "no job submitted"
			if actual != "" {
				msg = fmt.Sprintf("another job submitted: %s", actual)
			}
			return nil, &api.Error{Status: http.StatusConflict, Msg: msg}
		}
		return handler(w, r)
	}
}

func isMaxBytesError(err error) bool {
	var maxBytesError *http.MaxBytesError
	return errors.As(err, &maxBytesError)
}
