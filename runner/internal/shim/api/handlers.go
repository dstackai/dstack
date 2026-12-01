package api

import (
	"context"
	"errors"
	"net/http"

	"github.com/dstackai/dstack/runner/internal/common/api"
	"github.com/dstackai/dstack/runner/internal/common/log"
	"github.com/dstackai/dstack/runner/internal/shim"
	"github.com/dstackai/dstack/runner/internal/shim/components"
	"github.com/dstackai/dstack/runner/internal/shim/dcgm"
)

func (s *ShimServer) HealthcheckHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	s.mu.RLock()
	defer s.mu.RUnlock()

	return &HealthcheckResponse{
		Service:                 "dstack-shim",
		Version:                 s.version,
		SupportsVolumeMountPath: true,
	}, nil
}

func (s *ShimServer) AdmitVolumeMountsHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	var req VolumeMountsRequest
	if err := api.DecodeJSONBody(w, r, &req, true); err != nil {
		return nil, err
	}
	bootID, err := s.runner.AdmitVolumeMounts(req.Paths)
	if err != nil {
		return nil, volumeRequestError(err)
	}
	return &VolumeMountsResponse{BootID: bootID}, nil
}

// FlushVolumesHandler starts or polls a VM termination operation. It must outlive the request.
func (s *ShimServer) FlushVolumesHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	var req FlushVolumesRequest
	if err := api.DecodeJSONBody(w, r, &req, true); err != nil {
		return nil, err
	}
	result, err := s.runner.FlushVolumes(s.ctx, req.BootID, req.Paths)
	return result, volumeRequestError(err)
}

func volumeRequestError(err error) error {
	switch {
	case errors.Is(err, shim.ErrVolumeConflict):
		return &api.Error{Status: http.StatusConflict, Err: err}
	case errors.Is(err, shim.ErrMountUnsupported):
		return &api.Error{Status: http.StatusUnprocessableEntity, Err: err}
	case errors.Is(err, shim.ErrMountNotReady):
		return &api.Error{Status: http.StatusServiceUnavailable, Err: err}
	case errors.Is(err, shim.ErrRequest):
		return &api.Error{Status: http.StatusBadRequest, Err: err}
	}
	return err
}

func (s *ShimServer) ShutdownHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	var req ShutdownRequest
	if err := api.DecodeJSONBody(w, r, &req, true); err != nil {
		return nil, err
	}

	go func() {
		if err := s.Shutdown(s.ctx, req.Force); err != nil {
			log.Error(s.ctx, "Shutdown", "err", err)
		}
	}()

	return nil, nil
}

func (s *ShimServer) InstanceHealthHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	ctx := r.Context()
	response := InstanceHealthResponse{}
	if s.dcgmWrapper != nil {
		if dcgmHealth, err := s.dcgmWrapper.GetHealth(); err != nil {
			log.Error(ctx, "failed to get health from DCGM", "err", err)
		} else {
			response.DCGM = &dcgmHealth
		}
	}

	return &response, nil
}

func (s *ShimServer) InstanceInfoHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	response := InstanceInfoResponse{}
	// GPUs are detected once on startup, so this is not an expensive call.
	// The driver is a host-wide property, hence any GPU can be used as the source.
	if gpus := s.runner.Gpus(r.Context()); len(gpus) > 0 {
		response.GpuVendor = string(gpus[0].Vendor)
		response.GpuDriverVersion = gpus[0].DriverVersion
	}

	return &response, nil
}

func (s *ShimServer) TaskListHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	tasks := s.runner.TaskList()
	return &TaskListResponse{tasks}, nil
}

func (s *ShimServer) TaskInfoHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	taskInfo := s.runner.TaskInfo(r.PathValue("id"))
	if taskInfo.ID == "" {
		return nil, &api.Error{Status: http.StatusNotFound}
	}
	return TaskInfoResponse(taskInfo), nil
}

// TaskSubmitHandler submits AND runs a task
func (s *ShimServer) TaskSubmitHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	var req TaskSubmitRequest
	if err := api.DecodeJSONBody(w, r, &req, true); err != nil {
		return nil, err
	}
	if req.ID == "" {
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: "empty id"}
	}
	if req.Name == "" {
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: "empty name"}
	}
	if req.ImageName == "" {
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: "empty image_name"}
	}
	if req.ContainerUser == "" {
		req.ContainerUser = "root"
	}
	if req.NetworkMode == "" {
		req.NetworkMode = shim.NetworkModeHost
	}
	ctx := r.Context()
	taskConfig := shim.TaskConfig(req)
	if err := s.runner.Submit(ctx, taskConfig); err != nil {
		if errors.Is(err, shim.ErrRequest) {
			log.Info(ctx, "already submitted", "task", taskConfig.ID, "err", err)
			return nil, &api.Error{Status: http.StatusConflict, Err: err}
		}
		log.Error(ctx, "conflict", "task", taskConfig.ID, "err", err)
		return nil, &api.Error{Status: http.StatusInternalServerError, Err: err}
	}
	log.Info(ctx, "submitted", "task", taskConfig.ID)

	ctx = log.WithLogger(context.Background(), log.GetLogger(ctx))
	go func() {
		if err := s.runner.Start(ctx, taskConfig.ID); err != nil {
			log.Error(ctx, "failed to start", "task", taskConfig.ID, "err", err)
		}
	}()

	return s.runner.TaskInfo(taskConfig.ID), nil
}

func (s *ShimServer) TaskTerminateHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	ctx := r.Context()
	taskID := r.PathValue("id")
	var req TaskTerminateRequest
	if err := api.DecodeJSONBody(w, r, &req, true); err != nil {
		return nil, err
	}
	if err := s.runner.Terminate(ctx, taskID, req.Timeout, req.TerminationReason, req.TerminationMessage); err != nil {
		if errors.Is(err, shim.ErrNotFound) {
			log.Info(ctx, "not found", "task", taskID, "err", err)
			return nil, &api.Error{Status: http.StatusNotFound, Err: err}
		}
		if errors.Is(err, shim.ErrRequest) {
			log.Info(ctx, "conflict", "task", taskID, "err", err)
			return nil, &api.Error{Status: http.StatusConflict, Err: err}
		}
		log.Error(ctx, "failed to terminate", "task", taskID, "err", err)
		return nil, &api.Error{Status: http.StatusInternalServerError, Err: err}
	}
	log.Info(ctx, "terminated", "task", taskID)

	taskInfo := s.runner.TaskInfo(taskID)
	if taskInfo.ID == "" {
		return nil, &api.Error{Status: http.StatusNotFound}
	}
	return TaskInfoResponse(taskInfo), nil
}

func (s *ShimServer) TaskRemoveHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	ctx := r.Context()
	taskID := r.PathValue("id")
	if err := s.runner.Remove(ctx, taskID); err != nil {
		if errors.Is(err, shim.ErrNotFound) {
			log.Info(ctx, "not found", "task", taskID, "err", err)
			return nil, &api.Error{Status: http.StatusNotFound, Err: err}
		}
		if errors.Is(err, shim.ErrRequest) {
			log.Info(ctx, "not terminated", "task", taskID, "err", err)
			return nil, &api.Error{Status: http.StatusConflict, Err: err}
		}
		log.Error(ctx, "failed to remove", "task", taskID, "err", err)
		return nil, &api.Error{Status: http.StatusInternalServerError, Err: err}
	}
	log.Info(ctx, "removed", "task", taskID)
	return nil, nil
}

func (s *ShimServer) TaskMetricsHandler(w http.ResponseWriter, r *http.Request) {
	if s.dcgmExporter == nil {
		http.Error(w, "DCGM Exporter is not available", http.StatusNotFound)
		return
	}
	taskInfo := s.runner.TaskInfo(r.PathValue("id"))
	if taskInfo.ID == "" {
		http.Error(w, "Task not found", http.StatusNotFound)
		return
	}
	expfmtBody, err := s.dcgmExporter.Fetch(r.Context())
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadGateway)
		return
	}
	response := dcgm.FilterMetrics(expfmtBody, taskInfo.GpuIDs)
	_, _ = w.Write(response)
}

func (s *ShimServer) ComponentListHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	response := &ComponentListResponse{
		Components: []components.ComponentInfo{
			s.runnerManager.GetInfo(r.Context()),
			s.shimManager.GetInfo(r.Context()),
		},
	}
	return response, nil
}

func (s *ShimServer) ComponentInstallHandler(w http.ResponseWriter, r *http.Request) (interface{}, error) {
	var req ComponentInstallRequest
	if err := api.DecodeJSONBody(w, r, &req, true); err != nil {
		return nil, err
	}

	if req.Name == "" {
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: "empty name"}
	}

	var componentManager components.ComponentManager
	switch components.ComponentName(req.Name) {
	case components.ComponentNameRunner:
		componentManager = s.runnerManager
	case components.ComponentNameShim:
		componentManager = s.shimManager
	default:
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: "unknown component"}
	}

	if req.URL == "" {
		return nil, &api.Error{Status: http.StatusBadRequest, Msg: "empty url"}
	}

	// There is still a small chance of time-of-check race condition, but we ignore it.
	componentInfo := componentManager.GetInfo(r.Context())
	if componentInfo.Status == components.ComponentStatusInstalling {
		return nil, &api.Error{Status: http.StatusConflict, Msg: "already installing"}
	}

	s.bgJobsGroup.Go(func() {
		if err := componentManager.Install(s.bgJobsCtx, req.URL, true); err != nil {
			log.Error(s.bgJobsCtx, "component background install", "name", componentInfo.Name, "err", err)
		}
	})

	return nil, nil
}
