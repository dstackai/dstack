package shim

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"

	"github.com/dstackai/dstack/runner/internal/common/log"
	"github.com/dstackai/dstack/runner/internal/shim/backends"
)

func prepareVolumes(ctx context.Context, taskConfig TaskConfig) error {
	if len(taskConfig.Volumes) == 0 {
		return nil
	}
	log.Debug(ctx, "Preparing volumes...")
	for _, volume := range taskConfig.Volumes {
		backend, err := backends.GetBackend(volume.Backend)
		if err != nil {
			return fmt.Errorf("resolve volume backend for %q: %w", volume.Name, err)
		}

		if err := backend.PrepareVolume(ctx, volume, getVolumeMountPoint(volume.Name)); err != nil {
			return fmt.Errorf("prepare volume %q: %w", volume.Name, err)
		}
	}
	return nil
}

func unmountVolumes(ctx context.Context, taskConfig TaskConfig) error {
	if len(taskConfig.Volumes) == 0 {
		return nil
	}
	log.Debug(ctx, "Unmounting volumes...")
	var failed []string
	for _, volume := range taskConfig.Volumes {
		mountPoint := getVolumeMountPoint(volume.Name)
		cmd := exec.CommandContext(ctx, "mountpoint", mountPoint)
		if output, err := cmd.CombinedOutput(); err != nil {
			log.Info(ctx, "skipping", "mountpoint", mountPoint, "output", output)
			continue
		}
		cmd = exec.CommandContext(ctx, "umount", "-qf", mountPoint)
		if output, err := cmd.CombinedOutput(); err != nil {
			log.Error(ctx, "failed to unmount", "mountpoint", mountPoint, "output", output)
			failed = append(failed, mountPoint)
		} else {
			log.Debug(ctx, "unmounted", "mountpoint", mountPoint)
		}
	}
	if len(failed) > 0 {
		return fmt.Errorf("failed to unmount volume(s): %v", failed)
	}
	return nil
}

// volumeMountPointDir is a dstack-specific dir for volumes, used to avoid clashes with
// host dirs. /mnt/disks is used since on some VM images other places may not be
// writable (e.g. GCP COS).
const volumeMountPointDir = "/mnt/disks/dstack-volumes"

func getVolumeMountPoint(volumeName string) string {
	return filepath.Join(volumeMountPointDir, volumeName)
}

func prepareInstanceMountPoints(taskConfig TaskConfig) error {
	// If the instance volume directory doesn't exist, create it with world-writable permissions (0777)
	// to give any job user a permission to create new files
	// If the directory already exists, do nothing, don't mess with already set permissions, especially
	// on SSH fleets where permissions are managed by the host admin
	for _, mountPoint := range taskConfig.InstanceMounts {
		if _, err := os.Stat(mountPoint.InstancePath); errors.Is(err, os.ErrNotExist) {
			// All missing parent dirs are created with 0755 permissions
			if err = os.MkdirAll(mountPoint.InstancePath, 0o755); err != nil {
				return fmt.Errorf("create instance mount directory: %w", err)
			}
			if err = os.Chmod(mountPoint.InstancePath, 0o777); err != nil {
				return fmt.Errorf("chmod instance mount directory: %w", err)
			}
		} else if err != nil {
			return fmt.Errorf("stat instance mount directory: %w", err)
		}
	}
	return nil
}
