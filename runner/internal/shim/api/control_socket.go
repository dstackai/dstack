package api

import (
	"errors"
	"fmt"
	"net"
	"os"
	"os/user"
	"path/filepath"
	"strconv"

	"golang.org/x/sys/unix"
)

const controlSocketPath = "/run/dstack-shim/control.sock"

// Only management SSH sessions may connect. A private staging directory keeps
// the socket inaccessible until its ownership and permissions have been set.
func listenControlSocket(path, username string) (listener net.Listener, err error) {
	account, err := user.Lookup(username)
	if err != nil {
		return nil, err
	}
	uid, err := strconv.Atoi(account.Uid)
	if err != nil {
		return nil, err
	}
	dir := filepath.Dir(path)
	if err := os.Mkdir(dir, 0o711); err != nil && !errors.Is(err, os.ErrExist) {
		return nil, err
	}
	fd, err := unix.Open(dir, unix.O_RDONLY|unix.O_DIRECTORY|unix.O_NOFOLLOW|unix.O_CLOEXEC, 0)
	if err != nil {
		return nil, err
	}
	lock := os.NewFile(uintptr(fd), dir)
	defer func() {
		if err != nil {
			_ = lock.Close()
		}
	}()
	var st unix.Stat_t
	if err := unix.Fstat(fd, &st); err != nil {
		return nil, err
	}
	if st.Uid != 0 || st.Mode&0o022 != 0 {
		return nil, fmt.Errorf("shim control directory %q must be root-owned and writable only by root", dir)
	}
	// Keep the directory locked for the lifetime of the listener. Only a stale
	// socket from this shim's previous process can then be replaced.
	if err := unix.Flock(fd, unix.LOCK_EX|unix.LOCK_NB); err != nil {
		return nil, err
	}
	if err := lock.Chmod(0o711); err != nil {
		return nil, err
	}
	if previous, err := os.Lstat(path); err == nil && previous.Mode()&os.ModeSocket == 0 {
		return nil, fmt.Errorf("shim control path %q is not a socket", path)
	} else if err != nil && !errors.Is(err, os.ErrNotExist) {
		return nil, err
	}
	staging, err := os.MkdirTemp(dir, ".socket-")
	if err != nil {
		return nil, err
	}
	defer func() { _ = os.RemoveAll(staging) }()
	tmp := filepath.Join(staging, "s")
	sock, err := net.ListenUnix("unix", &net.UnixAddr{Name: tmp, Net: "unix"})
	if err != nil {
		return nil, err
	}
	sock.SetUnlinkOnClose(false)
	defer func() {
		if err != nil {
			_ = sock.Close()
		}
	}()
	if err := os.Chmod(tmp, 0o600); err != nil {
		return nil, err
	}
	if err := os.Chown(tmp, uid, -1); err != nil {
		return nil, err
	}
	if err := os.Rename(tmp, path); err != nil {
		return nil, err
	}
	return &controlListener{Listener: sock, lock: lock}, nil
}

type controlListener struct {
	net.Listener
	lock *os.File
}

func (l *controlListener) Close() error { return errors.Join(l.Listener.Close(), l.lock.Close()) }
