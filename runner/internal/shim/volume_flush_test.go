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
	t.Setenv("DSTACK_SHIM_VOLUME_FLUSH", "")
	require.NoError(t, runner.initVolumeFlush())
	require.Nil(t, runner.flush)
	require.Empty(t, runner.VolumeFlushBootID())
	_, err := runner.FlushVolumes(t.Context(), "another-boot", []string{"/dev/shm"})
	require.ErrorIs(t, err, ErrRequest)
	require.NoError(t, runner.Submit(t.Context(), TaskConfig{ID: "normal"}))
	t.Setenv("DSTACK_SHIM_VOLUME_FLUSH", "1")
	require.Error(t, runner.initVolumeFlush(), "an opted-in shim must honor the existing seal")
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
	require.ErrorIs(t, err, ErrFlushBootMismatch)
	for _, invalid := range [][]string{nil, {"relative"}, {"/"}, {"/tmp/../dev/shm"}} {
		_, err = runner.FlushVolumes(ctx, bootID, invalid)
		require.ErrorIs(t, err, ErrRequest)
	}
	require.NoFileExists(t, filepath.Join(runner.dockerParams.TasksDir(), volumeFlushSealName))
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
	require.ErrorIs(t, err, ErrFlushPathsChanged)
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
	id := runner.VolumeFlushBootID()
	_, err := runner.FlushVolumes(t.Context(), id, paths)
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
	id := runner.VolumeFlushBootID()
	_, err := runner.FlushVolumes(t.Context(), id, paths)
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
	require.False(t, runner.flush.seal.Complete)
}

type blockedTaskDir struct {
	DockerParameters
	resume chan struct{}
}

func (b *blockedTaskDir) MakeTaskDir(string) (string, error) {
	<-b.resume
	return "", errors.New("interrupted start")
}

func TestTerminalFlushRestoresSealAndChecksIdentity(t *testing.T) {
	ctx := t.Context()
	bootID, err := readBootID()
	require.NoError(t, err)
	first := newTestFlushRunner(t, &dockerClientMock{})
	path := "/dev/shm"
	paths := []string{path}
	_, err = first.FlushVolumes(ctx, bootID, paths)
	require.NoError(t, err)
	waitForFlushSignal(t, first.flush.attempt.done)
	require.NoError(t, first.flush.attempt.err)
	require.True(t, first.flush.seal.Complete)
	// Reopen the completed on-disk seal as a new shim. The same boot and path
	// set can replay done even if its kernel lacked persistent unique mount IDs.
	mountID := first.flush.seal.MountIDs[0]
	first.flush.seal.MountIDs[0] = 0
	require.NoError(t, first.saveVolumeFlushSeal())
	first.flush = nil
	require.NoError(t, first.initVolumeFlush())
	result, err := first.FlushVolumes(ctx, bootID, paths)
	require.NoError(t, err)
	require.Equal(t, VolumeFlushResult{Status: "done"}, result)
	require.Nil(t, first.flush.attempt)
	_, err = first.FlushVolumes(ctx, bootID, []string{"/other"})
	require.ErrorIs(t, err, ErrFlushPathsChanged)
	_, err = first.FlushVolumes(ctx, "previous-guest", paths)
	require.ErrorIs(t, err, ErrFlushBootMismatch)
	first.flush.seal.MountIDs[0] = mountID
	for _, tc := range []struct {
		name      string
		mutate    func(*volumeFlushSeal)
		wantError string
	}{
		{"same mount", func(*volumeFlushSeal) {}, ""},
		{"changed mount", func(s *volumeFlushSeal) { s.MountIDs[0]++ }, "changed since"},
		{"reboot", func(s *volumeFlushSeal) { s.BootID = "previous-boot" }, "VM rebooted"},
		{"reboot after completion", func(s *volumeFlushSeal) { s.BootID = "previous-boot"; s.Complete = true }, "VM rebooted"},
		{"no unique mount ID", func(s *volumeFlushSeal) { s.MountIDs[0] = 0 }, "manual recovery"},
		{"restart before mount verification", func(s *volumeFlushSeal) { s.MountIDs = nil }, "manual recovery"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			again := newTestFlushRunner(t, &dockerClientMock{})
			original := *first.flush.seal
			original.Complete = false
			original.MountIDs = append([]uint64(nil), first.flush.seal.MountIDs...)
			tc.mutate(&original)
			again.flush.seal = &original
			require.NoError(t, again.saveVolumeFlushSeal())
			again.flush = nil
			require.NoError(t, again.initVolumeFlush())
			require.ErrorIs(t, again.Submit(ctx, TaskConfig{ID: "stale-submit"}), ErrRequest)
			result, err := again.FlushVolumes(ctx, bootID, paths)
			require.NoError(t, err)
			require.Equal(t, "pending", result.Status)
			waitForFlushSignal(t, again.flush.attempt.done)
			result, err = again.FlushVolumes(ctx, bootID, paths)
			require.NoError(t, err)
			wantError := tc.wantError
			if first.flush.seal.MountIDs[0] == 0 && tc.name == "same mount" {
				wantError = "manual recovery" // Pre-6.8 Linux only supplies reusable mount IDs.
			}
			if wantError != "" {
				require.Equal(t, "failed", result.Status)
				require.Contains(t, result.Error, wantError)
			} else {
				require.Equal(t, "done", result.Status)
			}
		})
	}
}

func TestTerminalFlushRejectsReplacedMount(t *testing.T) {
	path := t.TempDir()
	mount := func() error { return unix.Mount("tmpfs", path, "tmpfs", 0, "size=1m") }
	if err := mount(); errors.Is(err, unix.EPERM) {
		t.Skip("replacing the original filesystem requires CAP_SYS_ADMIN")
	} else {
		require.NoError(t, err)
	}
	t.Cleanup(func() { _ = unix.Unmount(path, unix.MNT_DETACH) })
	ctx := t.Context()
	client := &flushDockerClient{entered: make(chan struct{}), resume: make(chan struct{})}
	runner := newTestFlushRunner(t, client)
	bootID, err := readBootID()
	require.NoError(t, err)
	paths := []string{path}
	_, err = runner.FlushVolumes(ctx, bootID, paths)
	require.NoError(t, err)
	waitForFlushSignal(t, client.entered)
	// The old FD survives a lazy detach. Success on it cannot certify the replacement.
	require.NoError(t, unix.Unmount(path, unix.MNT_DETACH))
	require.NoError(t, mount())
	close(client.resume)
	waitForFlushSignal(t, runner.flush.attempt.done)
	result, err := runner.FlushVolumes(ctx, bootID, paths)
	require.NoError(t, err)
	require.Equal(t, "failed", result.Status)
	require.Contains(t, result.Error, "changed during flush")

	result, err = runner.FlushVolumes(ctx, bootID, paths)
	require.NoError(t, err)
	require.Equal(t, "pending", result.Status)
	waitForFlushSignal(t, runner.flush.attempt.done)
	require.ErrorContains(t, runner.flush.attempt.err, "changed since termination started")
}

func TestOpenFlushMountRejectsPlainDirectoryAndSymlink(t *testing.T) {
	_, err := openFlushMount(t.TempDir())
	require.ErrorContains(t, err, "not a verified mount point")
	alias := filepath.Join(t.TempDir(), "alias")
	require.NoError(t, os.Symlink("/dev/shm", alias))
	_, err = openFlushMount(alias)
	require.ErrorIs(t, err, unix.ELOOP)
}

func newTestFlushRunner(t *testing.T, client docker.APIClient) *DockerRunner {
	t.Helper()
	t.Setenv("DSTACK_SHIM_VOLUME_FLUSH", "1")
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
