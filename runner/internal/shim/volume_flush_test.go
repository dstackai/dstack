package shim

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"testing"
	"testing/synctest"
	"time"

	dockertypes "github.com/docker/docker/api/types"
	"github.com/docker/docker/api/types/container"
	docker "github.com/docker/docker/client"
	"github.com/stretchr/testify/require"
	"golang.org/x/sys/unix"
)

func TestTerminalFlushDisabled(t *testing.T) {
	runner := newTestRunner(t, nil)
	marker := filepath.Join(runner.dockerParams.TasksDir(), volumeFlushSealName)
	require.NoError(t, os.WriteFile(marker, []byte("invalid marker"), 0o600))
	t.Setenv("DSTACK_SHIM_VOLUME_FLUSH_USER", "")
	t.Setenv("DSTACK_SHIM_VOLUME_FLUSH", "1")
	require.NoError(t, runner.initVolumeFlush())
	require.Nil(t, runner.flush)
	require.Empty(t, runner.VolumeFlushUser())
	_, err := runner.FlushVolumes(t.Context(), "another-boot", []string{"/dev/shm"})
	require.ErrorIs(t, err, ErrRequest)
	require.NoError(t, runner.Submit(t.Context(), TaskConfig{ID: "normal"}))
	t.Setenv("DSTACK_SHIM_VOLUME_FLUSH_USER", "root")
	require.Error(t, runner.initVolumeFlush(), "an opted-in shim must honor the existing seal")
}

func TestVolumeAdmissionRejectsUntrustedState(t *testing.T) {
	runner := newTestFlushRunner(t, &dockerClientMock{})
	_, err := runner.AdmitVolumeMounts([]string{"/dev/shm"})
	require.NoError(t, err)
	dir := runner.dockerParams.TasksDir()
	marker := filepath.Join(dir, volumeFlushSealName)
	require.NoError(t, os.Chmod(marker, 0666))
	require.ErrorContains(t, runner.initVolumeFlush(), "unsafe ownership, permissions, or file type")
	require.NoError(t, os.Chmod(marker, 0600))
	require.NoError(t, os.Chmod(dir, 0777))
	require.ErrorContains(t, runner.initVolumeFlush(), "unsafe ownership, permissions, or file type")
	require.NoError(t, os.Chmod(dir, 0700))
	require.NoError(t, os.Rename(marker, marker+".old"))
	require.NoError(t, os.Symlink(marker+".old", marker))
	require.ErrorIs(t, runner.initVolumeFlush(), unix.ELOOP)
	require.NoError(t, os.Remove(marker))
	// The previous protocol could mark a path complete without ever admitting it.
	previous := []byte(`{"boot_id":"previous","paths":["/dev/shm"],"mount_ids":[1],"complete":true}`)
	require.NoError(t, os.WriteFile(marker, previous, 0600))
	require.ErrorContains(t, runner.initVolumeFlush(), "invalid terminal volume flush seal")
}

// Exercise fsync and mount identity through a real mounted tmpfs.
func TestTerminalVolumeFlush(t *testing.T) {
	ctx := t.Context()
	bootID, err := readBootID()
	require.NoError(t, err)
	client := &flushDockerClient{
		entered: make(chan struct{}), resume: make(chan struct{}),
	}
	client.containers = []dockertypes.Container{
		taskContainerSummary("", "dangling-writer", containerStatePaused),
		taskContainerSummary("", "start-pending", "created"),
		taskContainerSummary("task-finished", "ordinary", "exited"),
	}
	client.inspect = map[string]dockertypes.ContainerJSON{
		"dangling-writer": {ContainerJSONBase: &dockertypes.ContainerJSONBase{
			HostConfig: &container.HostConfig{RestartPolicy: container.RestartPolicy{Name: container.RestartPolicyAlways}},
		}},
		"ordinary": {ContainerJSONBase: &dockertypes.ContainerJSONBase{HostConfig: &container.HostConfig{}}},
	}
	runner := newTestFlushRunner(t, client)
	paths := []string{"/dev/shm"}
	_, err = runner.FlushVolumes(ctx, "wrong-vm", paths)
	require.ErrorIs(t, err, ErrVolumeConflict)
	for _, invalid := range [][]string{nil, {"relative"}, {"/"}, {"/tmp/../dev/shm"}} {
		_, err = runner.FlushVolumes(ctx, bootID, invalid)
		require.ErrorIs(t, err, ErrRequest)
	}
	_, err = runner.FlushVolumes(ctx, bootID, paths)
	require.ErrorIs(t, err, ErrVolumeConflict)
	require.ErrorIs(t, runner.Submit(ctx, TaskConfig{ID: "too-early"}), ErrRequest)
	require.NoFileExists(t, filepath.Join(runner.dockerParams.TasksDir(), volumeFlushSealName))
	admitted, err := runner.AdmitVolumeMounts(paths)
	require.NoError(t, err)
	require.Equal(t, bootID, admitted)
	require.NoError(t, runner.Submit(ctx, TaskConfig{ID: "already-submitted"}))
	result, err := runner.FlushVolumes(ctx, bootID, paths)
	require.NoError(t, err)
	require.Equal(t, "pending", result.Status)
	waitForFlushSignal(t, client.entered)
	require.FileExists(t, filepath.Join(runner.dockerParams.TasksDir(), volumeFlushSealName))
	require.ErrorIs(t, runner.Submit(ctx, TaskConfig{ID: "late"}), ErrRequest)
	require.ErrorIs(t, runner.Start(ctx, "already-submitted"), ErrRequest)
	require.Equal(t, TaskStatusTerminated, runner.TaskInfo("already-submitted").Status)
	_, err = runner.FlushVolumes(ctx, bootID, []string{"/other-volume"})
	require.ErrorIs(t, err, ErrVolumeConflict)
	result, err = runner.FlushVolumes(ctx, bootID, []string{"/dev/shm", "/dev/shm"})
	require.NoError(t, err)
	require.Equal(t, "pending", result.Status)

	// Docker accepted stop, but still lists a writer. No filesystem flush may complete.
	close(client.resume)
	waitForFlushSignal(t, runner.flush.attempt.done)
	result, err = runner.FlushVolumes(ctx, bootID, paths)
	require.NoError(t, err)
	require.Equal(t, "failed", result.Status)
	require.Contains(t, result.Error, "dangling-writer")
	require.Equal(t, []string{"dangling-writer"}, client.stopped)
	require.Equal(t, []string{"start-pending"}, client.removed)

	client.containers[0].State = "exited"
	result, err = runner.FlushVolumes(ctx, bootID, paths)
	require.NoError(t, err)
	require.Equal(t, "pending", result.Status)
	waitForFlushSignal(t, runner.flush.attempt.done)
	for range 2 {
		result, err = runner.FlushVolumes(ctx, bootID, paths)
		require.NoError(t, err)
		require.Equal(t, VolumeFlushResult{Status: "done"}, result)
	}
	require.Equal(t, 4, client.lists)
	require.Equal(t, []string{"start-pending", "dangling-writer"}, client.removed)
	require.Len(t, client.containers, 1)
	require.Equal(t, "ordinary", client.containers[0].ID)
}

func TestTerminalFlushWaitsForRemovedInFlightStart(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		ctx := t.Context()
		client := &flushDockerClient{entered: make(chan struct{}), resume: make(chan struct{})}
		close(client.resume)
		runner := newTestFlushRunner(t, client)
		blocked := &blockedTaskDir{DockerParameters: runner.dockerParams, resume: make(chan struct{})}
		runner.dockerParams = blocked
		_, err := runner.AdmitVolumeMounts([]string{"/dev/shm"})
		require.NoError(t, err)
		require.NoError(t, runner.Submit(ctx, TaskConfig{ID: "in-flight"}))
		go func() { _ = runner.Start(ctx, "in-flight") }()
		synctest.Wait()
		require.Equal(t, TaskStatusPreparing, runner.TaskInfo("in-flight").Status)
		require.NoError(t, runner.Terminate(ctx, "in-flight", 0, "shutdown", ""))
		require.NoError(t, runner.Remove(ctx, "in-flight"))

		bootID, err := readBootID()
		require.NoError(t, err)
		result, err := runner.FlushVolumes(ctx, bootID, []string{"/dev/shm"})
		require.NoError(t, err)
		require.Equal(t, "pending", result.Status)
		synctest.Wait()
		require.Zero(t, client.lists, "must not certify the VM while Start can still create a container")

		close(blocked.resume)
		synctest.Wait()
		require.NoError(t, runner.flush.attempt.err)
		require.Equal(t, 2, client.lists)
	})
}

// Linux procfs has a real mount root but rejects directory fsync with EINVAL.
func TestTerminalFlushReportsFilesystemError(t *testing.T) {
	runner := newTestFlushRunner(t, &dockerClientMock{})
	paths := []string{"/proc"}
	id, err := runner.AdmitVolumeMounts(paths)
	require.NoError(t, err)
	_, err = runner.FlushVolumes(t.Context(), id, paths)
	require.NoError(t, err)
	waitForFlushSignal(t, runner.flush.attempt.done)
	require.ErrorIs(t, runner.flush.attempt.err, unix.EINVAL)
	result, err := runner.FlushVolumes(t.Context(), id, paths)
	require.NoError(t, err)
	require.Equal(t, "failed", result.Status)
	require.Contains(t, result.Error, `flush volume mount "/proc"`)
	require.ErrorIs(t, runner.Submit(t.Context(), TaskConfig{ID: "late"}), ErrRequest)
}

func TestTerminalFlushRequiresDurableCompletion(t *testing.T) {
	client := &flushDockerClient{entered: make(chan struct{}), resume: make(chan struct{})}
	runner := newTestFlushRunner(t, client)
	paths := []string{"/dev/shm"}
	id, err := runner.AdmitVolumeMounts(paths)
	require.NoError(t, err)
	_, err = runner.FlushVolumes(t.Context(), id, paths)
	require.NoError(t, err)
	waitForFlushSignal(t, client.entered)
	// Mount identities are already saved. Only the completion write will fail.
	path := filepath.Join(runner.dockerParams.TasksDir(), volumeFlushSealName+".tmp")
	require.NoError(t, os.Mkdir(path, 0o700))
	close(client.resume)
	waitForFlushSignal(t, runner.flush.attempt.done)
	result, err := runner.FlushVolumes(t.Context(), id, paths)
	require.NoError(t, err)
	require.Equal(t, "failed", result.Status)
	runner.flush = nil
	require.NoError(t, runner.initVolumeFlush())
	require.Equal(t, volumesFlushing, runner.flush.seal.Phase)
}

type blockedTaskDir struct {
	DockerParameters
	resume chan struct{}
}

func (b *blockedTaskDir) MakeTaskDir(string) (string, error) {
	<-b.resume
	return "", errors.New("interrupted start")
}

func TestTerminalFlushRestoresAdmissionAndCompletion(t *testing.T) {
	ctx := t.Context()
	runner := newTestFlushRunner(t, &dockerClientMock{})
	paths := []string{"/dev/shm"}
	bootID, err := runner.AdmitVolumeMounts(paths)
	require.NoError(t, err)
	runner.flush = nil
	require.NoError(t, runner.initVolumeFlush())
	again, err := runner.AdmitVolumeMounts(paths)
	require.NoError(t, err)
	require.Equal(t, bootID, again)
	_, err = runner.AdmitVolumeMounts([]string{"/proc"})
	require.ErrorIs(t, err, ErrVolumeConflict)
	_, err = runner.FlushVolumes(ctx, bootID, paths)
	require.NoError(t, err)
	waitForFlushSignal(t, runner.flush.attempt.done)
	require.Equal(t, volumesFlushed, runner.flush.seal.Phase)
	runner.flush = nil
	require.NoError(t, runner.initVolumeFlush())
	result, err := runner.FlushVolumes(ctx, bootID, paths)
	require.NoError(t, err)
	require.Equal(t, VolumeFlushResult{Status: "done"}, result)
	require.Nil(t, runner.flush.attempt)
	require.ErrorIs(t, runner.Submit(ctx, TaskConfig{ID: "late"}), ErrRequest)
	_, err = runner.AdmitVolumeMounts(paths)
	require.ErrorIs(t, err, ErrVolumeConflict)
	_, err = runner.FlushVolumes(ctx, bootID, []string{"/other"})
	require.ErrorIs(t, err, ErrVolumeConflict)
	_, err = runner.FlushVolumes(ctx, "previous", paths)
	require.ErrorIs(t, err, ErrVolumeConflict)
	for _, phase := range []string{volumesAdmitted, volumesFlushing, volumesFlushed} {
		previous := *runner.flush.seal
		previous.BootID = "previous-boot"
		previous.Phase = phase
		require.NoError(t, runner.saveVolumeFlushSeal(&previous))
		runner.flush = nil
		require.NoError(t, runner.initVolumeFlush())
		require.ErrorIs(t, runner.Submit(ctx, TaskConfig{ID: "other-boot"}), ErrRequest)
		_, err = runner.AdmitVolumeMounts(paths)
		require.ErrorIs(t, err, ErrVolumeConflict)
		_, err = runner.FlushVolumes(ctx, bootID, paths)
		require.ErrorIs(t, err, ErrVolumeConflict)
	}
}

func TestTerminalFlushRejectsReplacedMount(t *testing.T) {
	path := t.TempDir()
	paths := []string{path}
	ctx := t.Context()
	runner := newTestFlushRunner(t, &dockerClientMock{})
	mount := func() error { return unix.Mount("tmpfs", path, "tmpfs", 0, "size=1m") }
	_, err := runner.AdmitVolumeMounts(paths)
	require.ErrorIs(t, err, ErrMountNotReady)
	require.Nil(t, runner.flush.seal)
	if err := mount(); errors.Is(err, unix.EPERM) {
		t.Skip("replacing a mounted filesystem requires CAP_SYS_ADMIN")
	} else {
		require.NoError(t, err)
	}
	t.Cleanup(func() { _ = unix.Unmount(path, unix.MNT_DETACH) })
	id, err := runner.AdmitVolumeMounts(paths)
	require.NoError(t, err)
	bind := filepath.Join(t.TempDir(), "bind")
	require.NoError(t, runner.bindMountedVolume(path, bind))
	t.Cleanup(func() { _ = unix.Unmount(bind, unix.MNT_DETACH) })
	require.NoError(t, os.WriteFile(filepath.Join(bind, "original"), []byte("written"), 0600))
	require.NoError(t, unix.Unmount(path, unix.MNT_DETACH))
	require.NoError(t, mount())
	runner.flush = nil
	require.NoError(t, runner.initVolumeFlush())
	_, err = runner.AdmitVolumeMounts(paths)
	require.ErrorIs(t, err, ErrVolumeConflict)
	require.ErrorIs(t, runner.bindMountedVolume(path, filepath.Join(t.TempDir(), "late")), ErrVolumeConflict)
	require.ErrorIs(t, runner.bindMountedVolume("/dev/shm", filepath.Join(t.TempDir(), "unknown")), ErrVolumeConflict)
	require.NoFileExists(t, filepath.Join(path, "original"))
	require.FileExists(t, filepath.Join(bind, "original"))
	_, err = runner.FlushVolumes(ctx, id, paths)
	require.NoError(t, err)
	waitForFlushSignal(t, runner.flush.attempt.done)
	result, err := runner.FlushVolumes(ctx, id, paths)
	require.NoError(t, err)
	require.Equal(t, "failed", result.Status)
	require.Contains(t, result.Error, "changed since admission")
}

func TestOpenFlushMountRejectsPlainDirectoryAndSymlink(t *testing.T) {
	_, _, err := openVolumeMount(t.TempDir())
	require.ErrorContains(t, err, "not a verified mount point")
	alias := filepath.Join(t.TempDir(), "alias")
	require.NoError(t, os.Symlink("/dev/shm", alias))
	_, _, err = openVolumeMount(alias)
	require.ErrorIs(t, err, unix.ELOOP)
	r := newTestFlushRunner(t, &dockerClientMock{})
	_, err = r.AdmitVolumeMounts([]string{alias})
	require.ErrorIs(t, err, ErrMountUnsupported)
	_, err = r.AdmitVolumeMounts([]string{filepath.Join(t.TempDir(), "missing")})
	require.ErrorIs(t, err, ErrMountNotReady)
}

func newTestFlushRunner(t *testing.T, client docker.APIClient) *DockerRunner {
	t.Helper()
	f, _, err := openVolumeMount("/dev/shm")
	if errors.Is(err, errUniqueMountIDUnavailable) {
		t.Skip("volume admission needs Linux STATX_MNT_ID_UNIQUE")
	}
	require.NoError(t, err)
	require.NoError(t, f.Close())
	t.Setenv("DSTACK_SHIM_VOLUME_FLUSH_USER", "root")
	runner := newTestRunner(t, client)
	require.NoError(t, runner.initVolumeFlush())
	return runner
}

type flushDockerClient struct {
	dockerClientMock
	entered, resume chan struct{}
	lists           int
	removed         []string
}

func (c *flushDockerClient) ContainerList(_ context.Context, opts container.ListOptions) ([]dockertypes.Container, error) {
	if !opts.All || !opts.Filters.ExactMatch("label", LabelKeyIsTask+"="+LabelValueTrue) {
		return nil, errors.New("expected all dstack-managed containers")
	}
	c.lists++
	if c.lists == 1 {
		close(c.entered)
		<-c.resume
	}
	return slices.Clone(c.containers), nil
}

func (c *flushDockerClient) ContainerRemove(_ context.Context, id string, opts container.RemoveOptions) error {
	if opts.Force {
		return errors.New("must stop a running writer gracefully")
	}
	c.containers = slices.DeleteFunc(c.containers, func(c dockertypes.Container) bool { return c.ID == id })
	c.removed = append(c.removed, id)
	return nil
}

func waitForFlushSignal(t *testing.T, signal <-chan struct{}) {
	t.Helper()
	select {
	case <-signal:
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for flush worker")
	}
}
