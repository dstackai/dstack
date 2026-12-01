package shim

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"

	"github.com/docker/docker/api/types/container"
	"github.com/docker/docker/errdefs"
	"golang.org/x/sys/unix"

	"github.com/dstackai/dstack/runner/internal/common/types"
)

var (
	ErrFlushPathsChanged = errors.New("instance was sealed for a different set of volume mounts")
	ErrFlushBootMismatch = errors.New("instance boot ID differs from the admitted VM")
)

type VolumeFlushResult struct {
	Status string `json:"status"`
	Error  string `json:"error,omitempty"`
}

type terminalVolumeFlush struct {
	mu       sync.Mutex
	starts   sync.WaitGroup
	seal     *volumeFlushSeal
	recorded bool
	restored bool
	attempt  *volumeFlushAttempt
	// The worker keeps these descriptors until the shim exits. A regular mount ID
	// cannot be recycled while its original mount is pinned.
	pins map[string]*pinnedVolume
}

type volumeFlushSeal struct {
	BootID string   `json:"boot_id"`
	Paths  []string `json:"paths"`
	// Unique mount IDs survive a shim restart on this boot (Linux 6.8+).
	// A zero entry means that only the current shim's live pins can prove identity.
	MountIDs []uint64 `json:"mount_ids,omitempty"`
	Complete bool     `json:"complete,omitempty"`
}

type volumeFlushAttempt struct {
	done chan struct{}
	err  error
}

type pinnedVolume struct {
	*os.File
	mountID  uint64
	uniqueID uint64
}

// VolumeFlushBootID is empty on instances that did not opt in or lack a Linux boot ID.
func (d *DockerRunner) VolumeFlushBootID() string {
	if d.flush == nil {
		return ""
	}
	id, _ := readBootID()
	return id
}

// FlushVolumes seals the VM, then starts or polls one flush. The local seal must
// be durable before acknowledging the first request. Docker and volume I/O is
// done by the worker; disconnecting the caller does not cancel it.
func (d *DockerRunner) FlushVolumes(ctx context.Context, expectedBootID string, paths []string) (VolumeFlushResult, error) {
	f := d.flush
	if f == nil {
		return VolumeFlushResult{}, fmt.Errorf("%w: volume flushing is disabled", ErrRequest)
	}
	if expectedBootID == "" {
		return VolumeFlushResult{}, fmt.Errorf("%w: missing admitted VM boot ID", ErrRequest)
	}
	bootID, err := readBootID()
	if err != nil {
		return VolumeFlushResult{}, err
	}
	if expectedBootID != bootID {
		return VolumeFlushResult{}, ErrFlushBootMismatch
	}
	paths, err = canonicalFlushPaths(paths)
	if err != nil {
		return VolumeFlushResult{}, err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.seal == nil {
		f.seal = &volumeFlushSeal{BootID: bootID, Paths: paths}
	} else if !slices.Equal(f.seal.Paths, paths) {
		return VolumeFlushResult{}, ErrFlushPathsChanged
	}
	if !f.recorded {
		if err := d.saveVolumeFlushSeal(); err != nil {
			return VolumeFlushResult{}, err
		}
		f.recorded = true
	}
	if attempt := f.attempt; attempt != nil {
		select {
		case <-attempt.done:
			if attempt.err != nil {
				f.attempt = nil // Deliver the failure once before starting a retry.
				return VolumeFlushResult{Status: "failed", Error: attempt.err.Error()}, nil
			}
			return VolumeFlushResult{Status: "done"}, nil
		default:
			return VolumeFlushResult{Status: "pending"}, nil
		}
	}
	if f.seal.Complete && f.seal.BootID == bootID {
		return VolumeFlushResult{Status: "done"}, nil
	}
	attempt := &volumeFlushAttempt{done: make(chan struct{})}
	f.attempt = attempt
	go func() {
		attempt.err = d.flushStoppedVolumes(ctx)
		close(attempt.done)
	}()
	return VolumeFlushResult{Status: "pending"}, nil
}

func canonicalFlushPaths(paths []string) ([]string, error) {
	if len(paths) == 0 {
		return nil, fmt.Errorf("%w: empty volume mount set", ErrRequest)
	}
	for _, path := range paths {
		if !filepath.IsAbs(path) || path == "/" || filepath.Clean(path) != path || strings.ContainsRune(path, 0) {
			return nil, fmt.Errorf("%w: expected an absolute mount directory, got %q", ErrRequest, path)
		}
	}
	paths = slices.Clone(paths)
	slices.Sort(paths)
	return slices.Compact(paths), nil
}

// readBootID reads the Linux kernel boot identity shared by admission and terminal RPCs.
var readBootID = sync.OnceValues(func() (string, error) {
	id, err := os.ReadFile("/proc/sys/kernel/random/boot_id")
	if err != nil {
		return "", err
	}
	if value := strings.TrimSpace(string(id)); value != "" {
		return value, nil
	}
	return "", errors.New("Linux boot ID is unavailable")
})

const volumeFlushSealName = ".terminal-volume-flush.json"

func (d *DockerRunner) initVolumeFlush() error {
	if os.Getenv("DSTACK_SHIM_VOLUME_FLUSH") != "1" {
		return nil
	}
	d.flush = &terminalVolumeFlush{}
	path := filepath.Join(d.dockerParams.TasksDir(), volumeFlushSealName)
	data, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	var seal volumeFlushSeal
	if err := json.Unmarshal(data, &seal); err != nil {
		return err
	}
	paths, err := canonicalFlushPaths(seal.Paths)
	if err != nil || !slices.Equal(paths, seal.Paths) || seal.BootID == "" ||
		(len(seal.MountIDs) != 0 && len(seal.MountIDs) != len(paths)) {
		return errors.New("invalid terminal volume flush seal")
	}
	d.flush.seal = &seal
	d.flush.recorded = true
	d.flush.restored = true
	return nil
}

func (d *DockerRunner) saveVolumeFlushSeal() error {
	dir := d.dockerParams.TasksDir()
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	data, err := json.Marshal(d.flush.seal)
	if err != nil {
		return err
	}
	path := filepath.Join(dir, volumeFlushSealName)
	if err := writeFileSync(path+".tmp", data, 0o600); err != nil {
		return err
	}
	if err := os.Rename(path+".tmp", path); err != nil {
		return err
	}
	// Persist both the rename and a newly created tasks directory.
	for _, directory := range []string{dir, filepath.Dir(dir)} {
		file, err := os.Open(directory)
		if err != nil {
			return err
		}
		if err := errors.Join(file.Sync(), file.Close()); err != nil {
			return err
		}
	}
	return nil
}

func (d *DockerRunner) flushStoppedVolumes(ctx context.Context) error {
	f := d.flush
	bootID, err := readBootID()
	if err != nil {
		return err
	}
	if bootID != f.seal.BootID {
		return errors.New("VM rebooted after the termination seal; original mounts cannot be confirmed")
	}
	if f.restored && (len(f.seal.MountIDs) == 0 || slices.Contains(f.seal.MountIDs, 0)) {
		return errors.New("shim restarted without persistent mount identities; manual recovery is required")
	}
	// Pin the original mounts and persist their identities before starting the
	// flush, so a retry cannot certify a replacement filesystem at the same path.
	if f.pins == nil {
		f.pins = make(map[string]*pinnedVolume)
	}
	for i, path := range f.seal.Paths {
		mount, err := openFlushMount(path)
		if err != nil {
			return err
		}
		if prior := f.pins[path]; prior != nil {
			_ = mount.Close()
			if mount.mountID != prior.mountID {
				return fmt.Errorf("volume mount %q changed since termination started", path)
			}
			continue
		}
		if f.restored && f.seal.MountIDs[i] != mount.uniqueID {
			_ = mount.Close()
			return fmt.Errorf("volume mount %q changed since the shim restarted", path)
		}
		f.pins[path] = mount
	}
	if len(f.seal.MountIDs) == 0 {
		ids := make([]uint64, len(f.seal.Paths))
		for i, path := range f.seal.Paths {
			ids[i] = f.pins[path].uniqueID
		}
		f.seal.MountIDs = ids
		if err := d.saveVolumeFlushSeal(); err != nil {
			f.seal.MountIDs = nil
			return err
		}
	}
	if err := d.stopVolumeWriters(ctx); err != nil {
		return err
	}
	// fsync each pinned mount root, mirroring GNU sync -- <directory>.
	for _, path := range f.seal.Paths {
		if err := f.pins[path].Sync(); err != nil {
			return fmt.Errorf("flush volume mount %q: %w", path, err)
		}
	}
	// A mount can change while another remote filesystem is flushing.
	for _, path := range f.seal.Paths {
		current, err := openFlushMount(path)
		if err != nil {
			return err
		}
		_ = current.Close()
		if current.mountID != f.pins[path].mountID {
			return fmt.Errorf("volume mount %q changed during flush", path)
		}
	}
	// The same sealed guest can replay a lost acknowledgment after shim restart,
	// including on kernels without persistent unique mount IDs.
	f.seal.Complete = true
	if err := d.saveVolumeFlushSeal(); err != nil {
		f.seal.Complete = false
		return err
	}
	return nil
}

func openFlushMount(path string) (*pinnedVolume, error) {
	fd, err := unix.Openat2(unix.AT_FDCWD, path, &unix.OpenHow{
		Flags: unix.O_RDONLY | unix.O_DIRECTORY | unix.O_CLOEXEC, Resolve: unix.RESOLVE_NO_SYMLINKS,
	})
	if err != nil {
		return nil, fmt.Errorf("open volume mount %q: %w", path, err)
	}
	id, err := verifiedMountID(fd, path)
	if err != nil {
		_ = unix.Close(fd)
		return nil, err
	}
	var st unix.Statx_t
	err = unix.Statx(fd, "", unix.AT_EMPTY_PATH, unix.STATX_MNT_ID_UNIQUE, &st)
	if err != nil && !errors.Is(err, unix.EINVAL) {
		_ = unix.Close(fd)
		return nil, err
	}
	var uniqueID uint64
	if st.Mask&unix.STATX_MNT_ID_UNIQUE != 0 {
		uniqueID = st.Mnt_id
	}
	return &pinnedVolume{File: os.NewFile(uintptr(fd), path), mountID: id, uniqueID: uniqueID}, nil
}

func (d *DockerRunner) stopVolumeWriters(ctx context.Context) error {
	for _, task := range d.tasks.List() {
		if task.Status != TaskStatusTerminated {
			err := d.Terminate(ctx, task.ID, 10, string(types.TerminationReasonTerminatedByServer), "Instance is terminating")
			if err != nil && !errors.Is(err, ErrNotFound) && !errdefs.IsNotFound(err) {
				return err
			}
		}
	}
	// A task may disappear from TaskStorage while a Docker create/start request
	// is in flight. Sealing prevents further starts; wait for accepted ones.
	d.flush.starts.Wait()
	opts := container.ListOptions{All: true, Filters: taskContainerFilters()}
	containers, err := d.client.ContainerList(ctx, opts)
	if err != nil {
		return fmt.Errorf("list managed containers: %w", err)
	}
	for _, c := range containers {
		var err error
		switch c.State {
		case "exited", "dead":
			continue
		case "created":
			// A start accepted by Docker just before a shim restart may still run.
			// Removal without force conflicts if the container has already started.
			err = d.client.ContainerRemove(ctx, c.ID, container.RemoveOptions{})
		default:
			err = d.stopContainer(ctx, c.ID, 10)
		}
		if err != nil && !errdefs.IsNotFound(err) {
			return fmt.Errorf("quiesce managed container %q: %w", c.ID, err)
		}
	}
	containers, err = d.client.ContainerList(ctx, opts)
	if err != nil {
		return fmt.Errorf("verify stopped managed containers: %w", err)
	}
	for _, c := range containers {
		switch c.State {
		case "exited", "dead":
		default:
			return fmt.Errorf("managed container %q is still %s", c.ID, c.State)
		}
		// Shim creates containers with Docker's default no-restart policy. An
		// adopted container may instead restart when the Docker daemon restarts.
		info, err := d.client.ContainerInspect(ctx, c.ID)
		if errdefs.IsNotFound(err) {
			continue
		}
		if err != nil {
			return err
		}
		if info.ContainerJSONBase == nil || info.HostConfig == nil {
			return fmt.Errorf("missing restart policy for managed container %q", c.ID)
		}
		if !info.HostConfig.RestartPolicy.IsNone() {
			if err := d.client.ContainerRemove(ctx, c.ID, container.RemoveOptions{}); err != nil && !errdefs.IsNotFound(err) {
				return fmt.Errorf("remove restartable managed container %q: %w", c.ID, err)
			}
		}
	}
	return nil
}
