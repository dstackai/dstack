package api

import (
	"github.com/dstackai/dstack/runner/internal/shim"
	"github.com/dstackai/dstack/runner/internal/shim/components"
	"github.com/dstackai/dstack/runner/internal/shim/dcgm"
)

type HealthcheckResponse struct {
	Service                 string `json:"service"`
	Version                 string `json:"version"`
	SupportsVolumeMountPath bool   `json:"supports_volume_mount_path"`
}

type VolumeMountsRequest struct {
	Paths []string `json:"paths"`
}
type VolumeMountsResponse struct {
	BootID string `json:"boot_id"`
}
type FlushVolumesRequest struct {
	BootID string   `json:"boot_id"`
	Paths  []string `json:"paths"`
}

type ShutdownRequest struct {
	Force bool `json:"force"`
}

type InstanceHealthResponse struct {
	DCGM *dcgm.Health `json:"dcgm"`
}

// InstanceInfoResponse reports facts about the host observed by shim. Fields are
// omitted if the corresponding fact is not applicable or could not be detected.
type InstanceInfoResponse struct {
	GpuVendor        string `json:"gpu_vendor,omitempty"`
	GpuDriverVersion string `json:"gpu_driver_version,omitempty"`
}

type TaskListResponse struct {
	Tasks []*shim.TaskListItem `json:"tasks"`
}

type TaskInfoResponse struct {
	ID                 string             `json:"id"`
	Status             shim.TaskStatus    `json:"status"`
	TerminationReason  string             `json:"termination_reason"`
	TerminationMessage string             `json:"termination_message"`
	Ports              []shim.PortMapping `json:"ports"`

	ImagePullProgress *shim.ImagePullProgress `json:"image_pull_progress"`

	// The following fields are for debugging only, server doesn't need them
	ContainerName string   `json:"container_name"`
	ContainerID   string   `json:"container_id"`
	GpuIDs        []string `json:"gpus_ids"`
}

type TaskSubmitRequest = shim.TaskConfig

type TaskTerminateRequest struct {
	TerminationReason  string `json:"termination_reason"`
	TerminationMessage string `json:"termination_message"`
	Timeout            uint   `json:"timeout"`
}

type ComponentListResponse struct {
	Components []components.ComponentInfo `json:"components"`
}

type ComponentInstallRequest struct {
	Name string `json:"name"`
	URL  string `json:"url"`
}
