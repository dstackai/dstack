package api

import (
	"context"
	"errors"
	"net/http"
	"time"

	"github.com/gorilla/websocket"

	"github.com/dstackai/dstack/runner/internal/common/log"
)

type logsWsRequestParams struct {
	startTimestamp int64
}

var upgrader = websocket.Upgrader{
	CheckOrigin: func(r *http.Request) bool {
		return true
	},
}

func (s *Server) logsWsGetHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	// Counted before the upgrade: once the client sees the handshake complete, a shutdown that
	// starts waiting after that waits for this stream too
	release := s.trackWsStream()
	conn, err := upgrader.Upgrade(w, r, nil)
	if err != nil {
		release()
		return nil, err
	}
	requestParams, err := parseRequestParams(r)
	if err != nil {
		_ = conn.WriteMessage(
			websocket.CloseMessage,
			websocket.FormatCloseMessage(websocket.CloseUnsupportedData, err.Error()),
		)
		_ = conn.Close()
		release()
		return nil, nil
	}
	// todo memorize clientId?
	go func() {
		defer release()
		s.streamJobLogs(r.Context(), conn, requestParams)
	}()
	return nil, nil
}

func parseRequestParams(r *http.Request) (logsWsRequestParams, error) {
	query := r.URL.Query()
	startTimeStr := query.Get("start_time")
	var startTimestamp int64
	if startTimeStr != "" {
		t, err := time.Parse(time.RFC3339, startTimeStr)
		if err != nil {
			return logsWsRequestParams{}, errors.New("failed to parse start_time value")
		}
		startTimestamp = t.Unix()
	}
	return logsWsRequestParams{startTimestamp: startTimestamp}, nil
}

func (s *Server) streamJobLogs(ctx context.Context, conn *websocket.Conn, params logsWsRequestParams) {
	defer func() {
		// With a deadline of its own: the one set for the last message has long passed if the
		// stream has been idle since
		_ = conn.WriteControl(websocket.CloseMessage, nil, time.Now().Add(s.wsWriteTimeout))
		_ = conn.Close()
	}()
	currentPos := 0
	startTimestampMs := params.startTimestamp * 1000
	if startTimestampMs != 0 {
		// TODO: Replace currentPos linear search with binary search
		s.executor.RLock()
		jobLogsWsHistory := s.executor.GetJobWsLogsHistory()
		for _, logEntry := range jobLogsWsHistory {
			if logEntry.Timestamp < startTimestampMs {
				currentPos += 1
			} else {
				break
			}
		}
		s.executor.RUnlock()
	}
	for {
		s.executor.RLock()
		jobLogsWsHistory := s.executor.GetJobWsLogsHistory()
		select {
		case <-s.shutdownCh:
			if currentPos >= len(jobLogsWsHistory) {
				s.executor.RUnlock()
				return
			}
		default:
			if currentPos >= len(jobLogsWsHistory) {
				s.executor.RUnlock()
				time.Sleep(100 * time.Millisecond)
				continue
			}
		}
		for currentPos < len(jobLogsWsHistory) {
			// A client that has stopped reading, such as one whose network went away without
			// closing the connection, would otherwise block the write until sshd drops its
			// session. Meanwhile the stream holds the executor lock, which stalls the job's
			// output, and keeps the shutdown waiting for it.
			_ = conn.SetWriteDeadline(time.Now().Add(s.wsWriteTimeout))
			if err := conn.WriteMessage(websocket.BinaryMessage, jobLogsWsHistory[currentPos].Message); err != nil {
				s.executor.RUnlock()
				log.Error(ctx, "failed to write message", "err", err)
				return
			}
			currentPos++
		}
		s.executor.RUnlock()
	}
}
