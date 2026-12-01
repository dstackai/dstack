package api

import (
	"fmt"
	"net"
	"os"
	"os/exec"
	"os/user"
	"path/filepath"
	"strconv"
	"syscall"
	"testing"

	"github.com/stretchr/testify/require"
	"golang.org/x/sys/unix"
)

func TestControlListener(t *testing.T) {
	// The child probes effective connect permission under a different Unix account.
	if path := os.Getenv("DSTACK_TEST_CONTROL_SOCKET"); path != "" {
		c, err := net.Dial("unix", path)
		if os.Getenv("DSTACK_TEST_CONTROL_EXPECT_ACCESS") == "true" {
			require.NoError(t, err)
			require.NoError(t, c.Close())
		} else {
			require.ErrorIs(t, err, unix.EACCES)
		}
		return
	}
	r := NewDummyRunner()
	s := NewShimServer(t.Context(), "127.0.0.1:0", "test", r, nil, nil, nil, nil)
	tcp, err := s.listen("")
	require.NoError(t, err)
	require.Equal(t, "tcp", tcp.Addr().Network())
	require.NoError(t, tcp.Close())
	if os.Geteuid() != 0 {
		t.Skip("dropping process credentials requires root")
	}
	// Each test subprocess must be able to traverse the parent, including after setuid.
	parent, err := os.MkdirTemp("", "shim-control-")
	require.NoError(t, err)
	t.Cleanup(func() { _ = os.RemoveAll(parent) })
	require.NoError(t, os.Chmod(parent, 0711))
	path := filepath.Join(parent, "dstack-shim", "control.sock")
	r.socketUser = "nobody"
	l, err := s.listen(path)
	require.NoError(t, err)
	require.Equal(t, "unix", l.Addr().Network())
	info, err := os.Stat(path)
	require.NoError(t, err)
	require.Equal(t, os.FileMode(0600), info.Mode().Perm())
	var st unix.Stat_t
	require.NoError(t, unix.Stat(filepath.Dir(path), &st))
	require.Zero(t, st.Uid)
	require.EqualValues(t, 0711, st.Mode&0777)
	// A second daemon cannot replace the socket that is currently serving.
	_, err = s.listen(path)
	require.ErrorIs(t, err, unix.EWOULDBLOCK)
	for _, name := range []string{"nobody", "daemon"} {
		acct, err := user.Lookup(name)
		require.NoError(t, err)
		uid, err := strconv.Atoi(acct.Uid)
		require.NoError(t, err)
		gid, err := strconv.Atoi(acct.Gid)
		require.NoError(t, err)
		cmd := exec.Command("/proc/self/exe", "-test.run=^TestControlListener$")
		cmd.Env = append(os.Environ(), "DSTACK_TEST_CONTROL_SOCKET="+path, fmt.Sprintf("DSTACK_TEST_CONTROL_EXPECT_ACCESS=%t", name == r.socketUser))
		cmd.SysProcAttr = &syscall.SysProcAttr{Credential: &syscall.Credential{Uid: uint32(uid), Gid: uint32(gid)}}
		output, err := cmd.CombinedOutput()
		require.NoError(t, err, "%s", output)
	}
	require.NoError(t, l.Close())
	l, err = s.listen(path)
	require.NoError(t, err)
	require.NoError(t, l.Close())
	require.NoError(t, os.Remove(path))
	require.NoError(t, os.WriteFile(path, []byte("existing"), 0600))
	_, err = s.listen(path)
	require.ErrorContains(t, err, "not a socket")
}
