package backends

import "context"

type Backend interface {
	PrepareVolume(ctx context.Context, volume VolumeInfo, target string) error
}

type VolumeInfo struct {
	NFSSource  string `json:"nfs_source,omitempty"`
	Backend    string `json:"backend"`
	Name       string `json:"name"`
	VolumeId   string `json:"volume_id"`
	InitFs     bool   `json:"init_fs"`
	DeviceName string `json:"device_name"`
}
