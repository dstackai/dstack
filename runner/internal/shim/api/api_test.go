package api

import (
	"context"
	"sync"
	"sync/atomic"

	"github.com/dstackai/dstack/runner/internal/shim"
	"github.com/dstackai/dstack/runner/internal/shim/host"
)

type DummyRunner struct {
	tasks      map[string]bool
	gpus       []host.GpuInfo
	processed  atomic.Int64
	mu         sync.Mutex
	bootID     string
	socketUser string
}

func (ds *DummyRunner) Submit(ctx context.Context, cfg shim.TaskConfig) error {
	ds.mu.Lock()
	defer ds.mu.Unlock()
	if _, ok := ds.tasks[cfg.ID]; ok {
		return shim.ErrRequest
	}
	ds.tasks[cfg.ID] = true
	return nil
}

func (ds *DummyRunner) Start(context.Context, string) error {
	return nil
}

func (ds *DummyRunner) ProcessTasks(context.Context) {
	ds.processed.Add(1)
}

func (ds *DummyRunner) Terminate(context.Context, string, uint, string, string) error {
	return nil
}

func (ds *DummyRunner) Remove(context.Context, string) error {
	return nil
}

func (ds *DummyRunner) TaskList() []*shim.TaskListItem {
	return []*shim.TaskListItem{}
}

func (ds *DummyRunner) TaskInfo(taskID string) shim.TaskInfo {
	return shim.TaskInfo{}
}

func (ds *DummyRunner) VolumeFlushUser() string {
	return ds.socketUser
}
func (ds *DummyRunner) AdmitVolumeMounts(paths []string) (string, error) {
	if len(paths) == 0 {
		return "", shim.ErrRequest
	}
	return ds.bootID, nil
}

func (ds *DummyRunner) FlushVolumes(_ context.Context, bootID string, paths []string) (shim.VolumeFlushResult, error) {
	if len(paths) == 0 || bootID == "" {
		return shim.VolumeFlushResult{}, shim.ErrRequest
	}
	if bootID != ds.bootID {
		return shim.VolumeFlushResult{}, shim.ErrVolumeConflict
	}
	return shim.VolumeFlushResult{Status: "pending"}, nil
}

func (ds *DummyRunner) Resources(context.Context) shim.Resources {
	return shim.Resources{}
}

func (ds *DummyRunner) Gpus(context.Context) []host.GpuInfo {
	return ds.gpus
}

func NewDummyRunner() *DummyRunner {
	return &DummyRunner{
		tasks: map[string]bool{},
	}
}
