package api

import (
	"context"
	"errors"
	"fmt"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	commonapi "github.com/dstackai/dstack/runner/internal/common/api"
	"github.com/dstackai/dstack/runner/internal/common/gpu"
	"github.com/dstackai/dstack/runner/internal/shim"
	"github.com/dstackai/dstack/runner/internal/shim/host"
)

func TestHealthcheck(t *testing.T) {
	request := httptest.NewRequest("GET", "/api/healthcheck", nil)
	responseRecorder := httptest.NewRecorder()

	server := NewShimServer(context.Background(), ":12345", "0.0.1.dev2", NewDummyRunner(), nil, nil, nil, nil)

	f := commonapi.JSONResponseHandler(server.HealthcheckHandler)
	f(responseRecorder, request)

	if responseRecorder.Code != 200 {
		t.Errorf("Want status '%d', got '%d'", 200, responseRecorder.Code)
	}

	expected := `{"service":"dstack-shim","version":"0.0.1.dev2","supports_volume_mount_path":true}`

	if strings.TrimSpace(responseRecorder.Body.String()) != expected {
		t.Errorf("Want '%s', got '%s'", expected, responseRecorder.Body.String())
	}
}

// TestInstanceInfo goes through the router to also cover the endpoint registration
func TestInstanceInfo(t *testing.T) {
	request := httptest.NewRequest("GET", "/api/instance/info", nil)
	responseRecorder := httptest.NewRecorder()

	runner := NewDummyRunner()
	runner.gpus = []host.GpuInfo{
		{Vendor: gpu.GpuVendorNvidia, Name: "T4", Vram: 16384, DriverVersion: "570.86.15"},
	}
	server := NewShimServer(context.Background(), ":12346", "0.0.1.dev2", runner, nil, nil, nil, nil)

	server.httpServer.Handler.ServeHTTP(responseRecorder, request)

	if responseRecorder.Code != 200 {
		t.Errorf("Want status '%d', got '%d'", 200, responseRecorder.Code)
	}

	expected := `{"gpu_vendor":"nvidia","gpu_driver_version":"570.86.15"}`

	if strings.TrimSpace(responseRecorder.Body.String()) != expected {
		t.Errorf("Want '%s', got '%s'", expected, responseRecorder.Body.String())
	}
}

func TestFlushVolumesRoute(t *testing.T) {
	runner := NewDummyRunner()
	server := NewShimServer(t.Context(), ":12346", "test", runner, nil, nil, nil, nil)
	response := httptest.NewRecorder()
	server.httpServer.Handler.ServeHTTP(response, httptest.NewRequest("POST", "/api/instance/flush-volumes", nil))
	if response.Code != 404 {
		t.Fatalf("disabled flush returned %d", response.Code)
	}
	runner.socketUser = "root"
	runner.bootID = "5aa2c153-6803-4bcf-a6f7-f1ba65f7c092"
	server = NewShimServer(t.Context(), ":12346", "test", runner, nil, nil, nil, nil)
	response = httptest.NewRecorder()
	server.httpServer.Handler.ServeHTTP(response, httptest.NewRequest("POST", "/api/instance/volume-mounts", strings.NewReader(`{"paths":["/vol"]}`)))
	if response.Code != 200 || strings.TrimSpace(response.Body.String()) != fmt.Sprintf(`{"boot_id":"%s"}`, runner.bootID) {
		t.Fatalf("mount admission returned %d %s", response.Code, response.Body.String())
	}
	for _, tc := range []struct {
		body string
		code int
	}{
		{fmt.Sprintf(`{"boot_id":"%s","paths":["/vol"]}`, runner.bootID), 200},
		{`{"boot_id":"wrong","paths":["/vol"]}`, 409},
		{`{"paths":["/vol"]}`, 400},
	} {
		request := httptest.NewRequest("POST", "/api/instance/flush-volumes", strings.NewReader(tc.body))
		response := httptest.NewRecorder()
		server.httpServer.Handler.ServeHTTP(response, request)
		if response.Code != tc.code || (tc.code == 200 && strings.TrimSpace(response.Body.String()) != `{"status":"pending"}`) {
			t.Errorf("flush %s: got %d %s", tc.body, response.Code, response.Body.String())
		}
	}
}

func TestVolumeAdmissionErrorStatus(t *testing.T) {
	for _, tc := range []struct {
		err    error
		status int
	}{
		{shim.ErrMountUnsupported, 422}, {shim.ErrMountNotReady, 503}, {shim.ErrVolumeConflict, 409}, {shim.ErrRequest, 400},
	} {
		var apiErr *commonapi.Error
		if !errors.As(volumeRequestError(tc.err), &apiErr) || apiErr.Status != tc.status {
			t.Errorf("incorrect admission status for %v", tc.err)
		}
	}
}

func TestInstanceInfoWithoutGpus(t *testing.T) {
	request := httptest.NewRequest("GET", "/api/instance/info", nil)
	responseRecorder := httptest.NewRecorder()

	server := NewShimServer(context.Background(), ":12347", "0.0.1.dev2", NewDummyRunner(), nil, nil, nil, nil)

	f := commonapi.JSONResponseHandler(server.InstanceInfoHandler)
	f(responseRecorder, request)

	if responseRecorder.Code != 200 {
		t.Errorf("Want status '%d', got '%d'", 200, responseRecorder.Code)
	}

	expected := "{}"

	if strings.TrimSpace(responseRecorder.Body.String()) != expected {
		t.Errorf("Want '%s', got '%s'", expected, responseRecorder.Body.String())
	}
}

func TestTaskSubmit(t *testing.T) {
	server := NewShimServer(context.Background(), ":12340", "0.0.1.dev2", NewDummyRunner(), nil, nil, nil, nil)
	requestBody := `{
		"id": "dummy-id",
		"name": "dummy-name",
		"image_name": "ubuntu"
	}`

	request := httptest.NewRequest("POST", "/api/tasks", strings.NewReader(requestBody))
	responseRecorder := httptest.NewRecorder()
	firstSubmitPost := commonapi.JSONResponseHandler(server.TaskSubmitHandler)
	firstSubmitPost(responseRecorder, request)
	if responseRecorder.Code != 200 {
		t.Errorf("Want status '%d', got '%d'", 200, responseRecorder.Code)
	}

	request = httptest.NewRequest("POST", "/api/tasks", strings.NewReader(requestBody))
	responseRecorder = httptest.NewRecorder()
	secondSubmitPost := commonapi.JSONResponseHandler(server.TaskSubmitHandler)
	secondSubmitPost(responseRecorder, request)
	if responseRecorder.Code != 409 {
		t.Errorf("Want status '%d', got '%d'", 409, responseRecorder.Code)
	}
}

// TestServeProcessesTasks covers the background job that processes tasks
func TestServeProcessesTasks(t *testing.T) {
	runner := NewDummyRunner()
	server := NewShimServer(context.Background(), "localhost:12348", "0.0.1.dev2", runner, nil, nil, nil, nil)
	go func() { _ = server.Serve() }()

	// Tasks are processed immediately, without waiting for the first tick
	deadline := time.After(5 * time.Second)
	for runner.processed.Load() == 0 {
		select {
		case <-deadline:
			t.Fatal("Tasks have not been processed")
		case <-time.After(10 * time.Millisecond):
		}
	}

	// Shutdown waits for the background job to stop, therefore it hangs if the job
	// ignores the cancelled context
	shutdown := make(chan error, 1)
	go func() { shutdown <- server.Shutdown(context.Background(), false) }()
	select {
	case err := <-shutdown:
		if err != nil {
			t.Errorf("Shutdown: %s", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("Shutdown has not stopped the task processing job")
	}
}
