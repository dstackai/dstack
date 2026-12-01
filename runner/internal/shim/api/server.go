package api

import (
	"context"
	"errors"
	"net"
	"net/http"
	"reflect"
	"sync"
	"time"

	"github.com/dstackai/dstack/runner/internal/common/api"
	"github.com/dstackai/dstack/runner/internal/common/log"
	"github.com/dstackai/dstack/runner/internal/shim"
	"github.com/dstackai/dstack/runner/internal/shim/components"
	"github.com/dstackai/dstack/runner/internal/shim/dcgm"
	"github.com/dstackai/dstack/runner/internal/shim/host"
)

// taskProcessingInterval is how often task containers are inspected to detect
// finished tasks
const taskProcessingInterval = 1 * time.Second

type TaskRunner interface {
	Submit(context.Context, shim.TaskConfig) error
	Start(ctx context.Context, taskID string) error
	Terminate(ctx context.Context, taskID string, timeout uint, reason string, message string) error
	Remove(ctx context.Context, taskID string) error
	ProcessTasks(ctx context.Context)
	VolumeFlushUser() string
	AdmitVolumeMounts(paths []string) (string, error)
	FlushVolumes(ctx context.Context, bootID string, paths []string) (shim.VolumeFlushResult, error)

	Resources(context.Context) shim.Resources
	Gpus(context.Context) []host.GpuInfo
	TaskList() []*shim.TaskListItem
	TaskInfo(taskID string) shim.TaskInfo
}

type ShimServer struct {
	httpServer      *http.Server
	mu              sync.RWMutex
	ctx             context.Context
	inShutdown      bool
	inForceShutdown bool

	bgJobsCtx    context.Context
	bgJobsCancel context.CancelFunc
	bgJobsGroup  *sync.WaitGroup

	runner TaskRunner

	dcgmExporter *dcgm.DCGMExporter
	dcgmWrapper  dcgm.DCGMWrapperInterface // interface with nil value normalized to plain nil

	runnerManager components.ComponentManager
	shimManager   components.ComponentManager

	version string
}

func NewShimServer(
	ctx context.Context, address string, version string,
	runner TaskRunner, dcgmExporter *dcgm.DCGMExporter, dcgmWrapper dcgm.DCGMWrapperInterface,
	runnerManager components.ComponentManager, shimManager components.ComponentManager,
) *ShimServer {
	bgJobsCtx, bgJobsCancel := context.WithCancel(ctx)
	if dcgmWrapper != nil && reflect.ValueOf(dcgmWrapper).IsNil() {
		dcgmWrapper = nil
	}
	r := api.NewRouter()
	s := &ShimServer{
		httpServer: &http.Server{
			Addr:        address,
			Handler:     r,
			BaseContext: func(l net.Listener) context.Context { return ctx },
		},
		ctx: ctx,

		bgJobsCtx:    bgJobsCtx,
		bgJobsCancel: bgJobsCancel,
		bgJobsGroup:  &sync.WaitGroup{},

		runner: runner,

		dcgmExporter: dcgmExporter,
		dcgmWrapper:  dcgmWrapper,

		runnerManager: runnerManager,
		shimManager:   shimManager,

		version: version,
	}

	// The healthcheck endpoint should stay backward compatible, as it is used for negotiation
	r.AddHandler("GET", "/api/healthcheck", s.HealthcheckHandler)
	r.AddHandler("POST", "/api/shutdown", s.ShutdownHandler)
	r.AddHandler("GET", "/api/instance/health", s.InstanceHealthHandler)
	r.AddHandler("GET", "/api/instance/info", s.InstanceInfoHandler)
	if runner.VolumeFlushUser() != "" {
		r.AddHandler("POST", "/api/instance/volume-mounts", s.AdmitVolumeMountsHandler)
		r.AddHandler("POST", "/api/instance/flush-volumes", s.FlushVolumesHandler)
	}
	r.AddHandler("GET", "/api/components", s.ComponentListHandler)
	r.AddHandler("POST", "/api/components/install", s.ComponentInstallHandler)
	r.AddHandler("GET", "/api/tasks", s.TaskListHandler)
	r.AddHandler("GET", "/api/tasks/{id}", s.TaskInfoHandler)
	r.AddHandler("POST", "/api/tasks", s.TaskSubmitHandler)
	r.AddHandler("POST", "/api/tasks/{id}/terminate", s.TaskTerminateHandler)
	r.AddHandler("POST", "/api/tasks/{id}/remove", s.TaskRemoveHandler)
	r.HandleFunc("GET /metrics/tasks/{id}", s.TaskMetricsHandler)

	return s
}

func (s *ShimServer) Serve() error {
	listener, err := s.listen(controlSocketPath)
	if err != nil {
		return err
	}
	// Start before serving, so completed containers are reconciled before a status request.
	s.bgJobsGroup.Go(func() { s.processTasks(s.bgJobsCtx) })
	if err := s.httpServer.Serve(listener); err != nil && !errors.Is(err, http.ErrServerClosed) {
		return err
	}
	return nil
}

func (s *ShimServer) listen(controlPath string) (net.Listener, error) {
	if username := s.runner.VolumeFlushUser(); username != "" {
		return listenControlSocket(controlPath, username)
	}
	var config net.ListenConfig
	return config.Listen(s.ctx, "tcp", s.httpServer.Addr)
}

// processTasks processes tasks periodically until ctx is cancelled by Shutdown()
func (s *ShimServer) processTasks(ctx context.Context) {
	ticker := time.NewTicker(taskProcessingInterval)
	defer ticker.Stop()
	for {
		s.runner.ProcessTasks(ctx)
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (s *ShimServer) Shutdown(ctx context.Context, force bool) error {
	s.mu.Lock()

	if s.inForceShutdown || s.inShutdown && !force {
		log.Info(ctx, "Already shutting down, ignoring request")
		s.mu.Unlock()
		return nil
	}

	s.inShutdown = true
	if force {
		s.inForceShutdown = true
	}
	s.mu.Unlock()

	log.Info(ctx, "Shutting down", "force", force)
	s.bgJobsCancel()
	if force {
		return s.httpServer.Close()
	}
	err := s.httpServer.Shutdown(ctx)
	s.bgJobsGroup.Wait()
	return err
}
