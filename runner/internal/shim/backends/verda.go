package backends

import (
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
)

var verdaSource = regexp.MustCompile(`^nfs[.][a-z0-9-]+[.]datacrunch[.]io:/?[a-zA-Z0-9_-]+$`)

type verdaBackend struct{}

func (verdaBackend) PrepareVolume(ctx context.Context, volume VolumeInfo, target string) error {
	if volume.InitFs || !verdaSource.MatchString(volume.NFSSource) ||
		volume.Name == "" || volume.Name == "." || volume.Name == ".." ||
		filepath.Base(volume.Name) != volume.Name {
		return errors.New("invalid Verda shared filesystem")
	}

	if err := os.MkdirAll(target, 0755); err != nil {
		return err
	}

	info, err := os.Lstat(target)
	if err != nil || !info.IsDir() {
		return errors.New("invalid NFS mount directory")
	}

	cmd := exec.CommandContext(ctx, "mount", "-t", "nfs", "-o", "nconnect=16", volume.NFSSource, target)
	if output, err := cmd.CombinedOutput(); err != nil {
		return fmt.Errorf("mount NFS: %w: %s", err, output)
	}
	return nil
}
