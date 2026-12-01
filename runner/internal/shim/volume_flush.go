package shim

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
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
	ErrVolumeConflict   = errors.New("volume admission conflict")
	ErrMountNotReady    = errors.New("volume mounts are not ready")
	ErrMountUnsupported = errors.New("volume mount cannot be admitted")
)

type VolumeFlushResult struct {
	Status string `json:"status"`
	Error  string `json:"error,omitempty"`
}

type terminalVolumeFlush struct {
	user      string
	mu        sync.Mutex
	admission sync.Mutex
	starts    sync.WaitGroup
	seal      *volumeFlushSeal
	attempt   *volumeFlushAttempt
}

const (
	volumesAdmitted = "admitted"
	volumesFlushing = "flushing"
	volumesFlushed  = "flushed"
)

// A record is immutable once published. MountIDs are unique on the recorded boot.
type volumeFlushSeal struct {
	BootID   string   `json:"boot_id"`
	Paths    []string `json:"paths"`
	MountIDs []uint64 `json:"mount_ids"`
	Phase    string   `json:"phase"`
}

type volumeFlushAttempt struct {
	done chan struct{}
	err  error
}

func (d *DockerRunner) VolumeFlushUser() string {
	if d.flush == nil {
		return ""
	}
	return d.flush.user
}

// AdmitVolumeMounts fixes the filesystem identities before this VM accepts any tasks.
// A replay after a lost reply verifies the original identities without replacing them.
func (d *DockerRunner) AdmitVolumeMounts(paths []string) (string, error) {
	f := d.flush
	if f == nil {
		return "", fmt.Errorf("%w: volume admission is disabled", ErrRequest)
	}
	paths, err := canonicalFlushPaths(paths)
	if err != nil {
		return "", err
	}
	bootID, err := readBootID()
	if err != nil {
		return "", err
	}
	// A stalled provider mount must not tie up subsequent callers or unrelated shim requests.
	if !f.admission.TryLock() {
		return "", fmt.Errorf("%w: verification in progress", ErrMountNotReady)
	}
	defer f.admission.Unlock()
	f.mu.Lock()
	seal := f.seal
	f.mu.Unlock()
	if seal != nil {
		if err := seal.matches(bootID, paths); err != nil {
			return "", err
		}
		if seal.Phase != volumesAdmitted {
			return "", fmt.Errorf("%w: instance is terminating", ErrVolumeConflict)
		}
	}
	ids := make([]uint64, len(paths))
	for i, path := range paths {
		file, id, err := openVolumeMount(path)
		if err != nil {
			if errors.Is(err, errUniqueMountIDUnavailable) || errors.Is(err, unix.EACCES) || errors.Is(err, unix.EPERM) || errors.Is(err, unix.ELOOP) {
				return "", fmt.Errorf("%w: %w", ErrMountUnsupported, err)
			}
			return "", fmt.Errorf("%w: %w", ErrMountNotReady, err)
		}
		defer file.Close()
		if seal != nil && seal.MountIDs[i] != id {
			return "", fmt.Errorf("%w: volume mount %q changed since admission", ErrVolumeConflict, path)
		}
		ids[i] = id
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.seal != seal {
		return "", fmt.Errorf("%w: instance is terminating", ErrVolumeConflict)
	}
	if seal == nil {
		if err := d.saveVolumeFlushSeal(&volumeFlushSeal{BootID: bootID, Paths: paths, MountIDs: ids, Phase: volumesAdmitted}); err != nil {
			return "", err
		}
	}
	return bootID, nil
}

func (s *volumeFlushSeal) matches(bootID string, paths []string) error {
	if s == nil {
		return fmt.Errorf("%w: no volume mounts were admitted", ErrVolumeConflict)
	}
	if s.BootID != bootID {
		return fmt.Errorf("%w: VM boot changed since admission", ErrVolumeConflict)
	}
	if !slices.Equal(s.Paths, paths) {
		return fmt.Errorf("%w: different set of admitted mount paths", ErrVolumeConflict)
	}
	return nil
}

// canStart must be checked under mu together with accepting the submission/start.
func (f *terminalVolumeFlush) canStart() bool {
	id, err := readBootID()
	return err == nil && f.seal != nil && f.seal.BootID == id && f.seal.Phase == volumesAdmitted
}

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
		return VolumeFlushResult{}, fmt.Errorf("%w: unexpected VM boot ID", ErrVolumeConflict)
	}
	paths, err = canonicalFlushPaths(paths)
	if err != nil {
		return VolumeFlushResult{}, err
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if err := f.seal.matches(bootID, paths); err != nil {
		return VolumeFlushResult{}, err
	}
	if f.seal.Phase == volumesFlushed {
		return VolumeFlushResult{Status: "done"}, nil
	}
	if f.seal.Phase == volumesAdmitted {
		if err := d.setVolumePhase(volumesFlushing); err != nil {
			return VolumeFlushResult{}, err
		}
	}
	if attempt := f.attempt; attempt != nil {
		select {
		case <-attempt.done:
			f.attempt = nil
			return VolumeFlushResult{Status: "failed", Error: attempt.err.Error()}, nil
		default:
			return VolumeFlushResult{Status: "pending"}, nil
		}
	}
	attempt := &volumeFlushAttempt{done: make(chan struct{})}
	seal := f.seal
	f.attempt = attempt
	go func() {
		attempt.err = d.flushStoppedVolumes(ctx, seal)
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
	return "", errors.New("guest boot ID is unavailable")
})

const volumeFlushSealName = ".terminal-volume-flush.json"

func (d *DockerRunner) initVolumeFlush() error {
	user := os.Getenv("DSTACK_SHIM_VOLUME_FLUSH_USER")
	if user == "" {
		return nil
	}
	d.flush = &terminalVolumeFlush{user: user}
	dir, err := openVolumeState(unix.AT_FDCWD, d.dockerParams.TasksDir(), unix.S_IFDIR)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	defer dir.Close()
	marker, err := openVolumeState(int(dir.Fd()), volumeFlushSealName, unix.S_IFREG)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	defer marker.Close()
	data, err := io.ReadAll(marker)
	if err != nil {
		return err
	}
	var seal volumeFlushSeal
	if err := json.Unmarshal(data, &seal); err != nil {
		return err
	}
	paths, err := canonicalFlushPaths(seal.Paths)
	if err != nil || !slices.Equal(paths, seal.Paths) || seal.BootID == "" ||
		len(seal.MountIDs) != len(paths) || slices.Contains(seal.MountIDs, 0) ||
		(seal.Phase != volumesAdmitted && seal.Phase != volumesFlushing && seal.Phase != volumesFlushed) {
		return errors.New("invalid terminal volume flush seal")
	}
	d.flush.seal = &seal
	return nil
}

// setVolumePhase and saveVolumeFlushSeal publish a new immutable record under flush.mu.
func (d *DockerRunner) setVolumePhase(phase string) error {
	next := *d.flush.seal
	next.Phase = phase
	return d.saveVolumeFlushSeal(&next)
}

func (d *DockerRunner) saveVolumeFlushSeal(seal *volumeFlushSeal) error {
	path := d.dockerParams.TasksDir()
	if err := os.MkdirAll(path, 0o700); err != nil {
		return err
	}
	dir, err := openVolumeState(unix.AT_FDCWD, path, unix.S_IFDIR)
	if err != nil {
		return err
	}
	defer dir.Close()
	data, err := json.Marshal(seal)
	if err != nil {
		return err
	}
	dirFD := int(dir.Fd())
	const tmp = volumeFlushSealName + ".tmp"
	if err := unix.Unlinkat(dirFD, tmp, 0); err != nil && !errors.Is(err, unix.ENOENT) {
		return err
	}
	fd, err := unix.Openat(dirFD, tmp, unix.O_WRONLY|unix.O_CREAT|unix.O_EXCL|unix.O_CLOEXEC, 0o600)
	if err != nil {
		return err
	}
	file := os.NewFile(uintptr(fd), tmp)
	if _, err = file.Write(data); err == nil {
		err = file.Sync()
	}
	if err := errors.Join(err, file.Close()); err != nil {
		return err
	}
	if err := unix.Renameat(dirFD, tmp, dirFD, volumeFlushSealName); err != nil {
		return err
	}
	if err := dir.Sync(); err != nil {
		return err
	}
	parent, err := os.Open(filepath.Dir(path))
	if err != nil {
		return err
	}
	if err := errors.Join(parent.Sync(), parent.Close()); err != nil {
		return err
	}
	d.flush.seal = seal
	return nil
}

// Only shim-owned state can authorize a bind or replay a completed flush.
func openVolumeState(dirFD int, path string, kind uint32) (*os.File, error) {
	fd, err := unix.Openat2(dirFD, path, &unix.OpenHow{Flags: unix.O_RDONLY | unix.O_CLOEXEC | unix.O_NONBLOCK, Resolve: unix.RESOLVE_NO_SYMLINKS})
	if err != nil {
		return nil, err
	}
	var st unix.Stat_t
	if err = unix.Fstat(fd, &st); err == nil && (st.Mode&unix.S_IFMT != kind || st.Uid != uint32(os.Geteuid()) || st.Mode&0o022 != 0) {
		err = fmt.Errorf("unsafe ownership, permissions, or file type for volume state %q", path)
	}
	if err != nil {
		_ = unix.Close(fd)
		return nil, err
	}
	return os.NewFile(uintptr(fd), path), nil
}

func (d *DockerRunner) flushStoppedVolumes(ctx context.Context, seal *volumeFlushSeal) error {
	if err := d.stopVolumeWriters(ctx); err != nil {
		return err
	}
	for i, path := range seal.Paths {
		f, id, err := openVolumeMount(path)
		if err != nil {
			return err
		}
		if id != seal.MountIDs[i] {
			_ = f.Close()
			return fmt.Errorf("volume mount %q changed since admission", path)
		}
		// fsync the same verified directory descriptor, mirroring GNU sync -- <directory>.
		err = f.Sync()
		closeErr := f.Close()
		if err := errors.Join(err, closeErr); err != nil {
			return fmt.Errorf("flush volume mount %q: %w", path, err)
		}
	}
	for i, path := range seal.Paths {
		f, id, err := openVolumeMount(path)
		if err != nil {
			return err
		}
		_ = f.Close()
		if id != seal.MountIDs[i] {
			return fmt.Errorf("volume mount %q changed during flush", path)
		}
	}
	d.flush.mu.Lock()
	defer d.flush.mu.Unlock()
	return d.setVolumePhase(volumesFlushed)
}

func openVolumeMount(path string) (*os.File, uint64, error) {
	fd, err := unix.Openat2(unix.AT_FDCWD, path, &unix.OpenHow{
		Flags: unix.O_RDONLY | unix.O_DIRECTORY | unix.O_CLOEXEC, Resolve: unix.RESOLVE_NO_SYMLINKS,
	})
	if err != nil {
		return nil, 0, fmt.Errorf("open volume mount %q: %w", path, err)
	}
	id, err := verifiedMountID(fd, path, unix.STATX_MNT_ID_UNIQUE)
	if err != nil {
		_ = unix.Close(fd)
		return nil, 0, err
	}
	return os.NewFile(uintptr(fd), path), id, nil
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
