//go:build linux

// dstack-runner is supported only in Linux environments.

package main

import (
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/signal"
	"path"
	"path/filepath"
	"syscall"

	"github.com/sirupsen/logrus"
	"github.com/urfave/cli/v3"

	"github.com/dstackai/dstack/runner/internal/common/consts"
	"github.com/dstackai/dstack/runner/internal/common/log"
	"github.com/dstackai/dstack/runner/internal/runner/api"
	"github.com/dstackai/dstack/runner/internal/runner/executor"
	linuxuser "github.com/dstackai/dstack/runner/internal/runner/linux/user"
	"github.com/dstackai/dstack/runner/internal/runner/ssh"
)

// Version is a build-time variable. The value is overridden by ldflags.
// The "latest" default marks a dev build; the server treats it as the newest version.
var Version = "latest"

func main() {
	os.Exit(mainInner())
}

func mainInner() int {
	var tempDir string
	var httpAddress string
	var httpPort int
	var sshPort int
	var sshAuthorizedKeys []string
	var sshLogLevel string
	var externalSshd bool
	var dstackDir string
	var logLevel string

	cmd := &cli.Command{
		Name:    "dstack-runner",
		Usage:   "configure and start dstack-runner",
		Version: Version,
		Flags: []cli.Flag{
			&cli.StringFlag{
				Name:        "log-level",
				Value:       "info",
				Usage:       "log verbosity level: fatal, error, warning, info, debug, trace",
				Destination: &logLevel,
			},
		},
		Commands: []*cli.Command{
			{
				Name:  "start",
				Usage: "Start dstack-runner",
				Flags: []cli.Flag{
					&cli.StringFlag{
						Name:        "temp-dir",
						Usage:       "Temporary directory for logs and other files",
						Value:       consts.RunnerTempDir,
						Destination: &tempDir,
						TakesFile:   true,
					},
					&cli.StringFlag{
						Name:        "http-address",
						Usage:       "Set a http bind address",
						Value:       "",
						DefaultText: "all interfaces",
						Destination: &httpAddress,
					},
					&cli.IntFlag{
						Name:        "http-port",
						Usage:       "Set a http port",
						Value:       consts.RunnerHTTPPort,
						Destination: &httpPort,
					},
					&cli.IntFlag{
						Name:        "ssh-port",
						Usage:       "Set the ssh port",
						Value:       consts.RunnerSSHPort,
						Destination: &sshPort,
					},
					&cli.StringSliceFlag{
						Name:        "ssh-authorized-key",
						Usage:       "dstack server or user authorized key. May be specified multiple times",
						Destination: &sshAuthorizedKeys,
					},
					&cli.StringFlag{
						Name:        "ssh-log-level",
						Value:       "INFO",
						Usage:       "ssh LogLevel, see sshd_config(5)",
						Destination: &sshLogLevel,
					},
					&cli.BoolFlag{
						Name: "external-sshd",
						Usage: "Do not start sshd, use an SSH server already listening on --ssh-port " +
							"and authorize keys via ~/.ssh/authorized_keys. " +
							"Allows running as a regular user in containers where root is not available",
						Destination: &externalSshd,
					},
					&cli.StringFlag{
						Name:        "dstack-dir",
						Usage:       "Directory for dstack files. Must be writable by the runner user",
						Value:       consts.RunnerDstackDir,
						Destination: &dstackDir,
						TakesFile:   true,
					},
					// --home-dir is not used since 0.20.4, but the flag was retained as no-op
					// for compatibility with pre-0.20.4 shims; remove the flag eventually
					&cli.StringFlag{
						Name:   "home-dir",
						Hidden: true,
					},
				},
				Action: func(ctx context.Context, cmd *cli.Command) error {
					logLvl, err := log.ParseLevel(logLevel)
					if err != nil {
						return err
					}
					return start(ctx, logLvl, tempDir, httpAddress, httpPort, sshPort, sshAuthorizedKeys, sshLogLevel, externalSshd, dstackDir)
				},
			},
		},
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM, syscall.SIGQUIT)
	defer stop()

	if err := cmd.Run(ctx, os.Args); err != nil {
		log.Error(ctx, err.Error())
		return 1
	}

	return 0
}

func start(
	ctx context.Context,
	logLevel int, tempDir string,
	httpAddress string, httpPort int,
	sshPort int, sshAuthorizedKeys []string, sshLogLevel string,
	externalSshd bool, dstackDir string,
) (err error) {
	if err := os.MkdirAll(tempDir, 0o755); err != nil {
		return fmt.Errorf("create temp directory: %w", err)
	}

	defaultLogFile, err := log.CreateAppendFile(filepath.Join(tempDir, consts.RunnerDefaultLogFileName))
	if err != nil {
		return fmt.Errorf("create default log file: %w", err)
	}
	originalLogOutput := log.DefaultEntry.Logger.Out
	defer func() {
		// Restored first, so that nothing logged later, such as the error that mainInner logs
		// again, is written to the closed file
		log.DefaultEntry.Logger.SetOutput(originalLogOutput)
		if err := defaultLogFile.Close(); err != nil {
			log.Error(ctx, "Failed to close default log file", "err", err)
		}
	}()
	log.DefaultEntry.Logger.SetOutput(io.MultiWriter(os.Stdout, defaultLogFile))
	log.DefaultEntry.Logger.SetLevel(logrus.Level(logLevel))
	defer func() {
		// Called before defaultLogFile is closed, so that the outcome is the last line in the
		// file as well. mainInner logs the error again, which also covers errors returned before
		// the log file is set up
		if err != nil {
			log.Error(ctx, err.Error())
			return
		}
		log.Info(ctx, "Exiting")
	}()

	currentUser, err := linuxuser.FromCurrentProcess()
	if err != nil {
		return fmt.Errorf("get current process user: %w", err)
	}
	if !externalSshd && !currentUser.IsRoot() {
		return fmt.Errorf("must be root: %s", currentUser)
	}
	if currentUser.HomeDir == "" {
		fallbackHomeDir := "/root"
		if !currentUser.IsRoot() {
			fallbackHomeDir = tempDir
		}
		log.Warning(ctx, "Current user does not have home dir, using a fallback", "user", currentUser, "home", fallbackHomeDir)
		currentUser.HomeDir = fallbackHomeDir
	}
	// Fix the current process HOME, just in case some internals require it (e.g., they use os.UserHomeDir() or
	// spawn a child process which uses that variable)
	envHome, envHomeIsSet := os.LookupEnv("HOME")
	if envHome != currentUser.HomeDir {
		if !envHomeIsSet {
			log.Warning(ctx, "HOME is not set, setting the value", "home", currentUser.HomeDir)
		} else {
			log.Warning(ctx, "HOME is incorrect, fixing the value", "current", envHome, "home", currentUser.HomeDir)
		}
		if err := os.Setenv("HOME", currentUser.HomeDir); err != nil {
			return fmt.Errorf("set HOME: %w", err)
		}
	}
	log.Trace(ctx, "Running as", "user", currentUser)

	var sshd ssh.SshdManager
	if externalSshd {
		// The platform provides the SSH server. The runner runs as a regular user, so it cannot
		// fix ownership of dstackDir, it only needs to be able to write there.
		if err := os.MkdirAll(dstackDir, 0o755); err != nil {
			return fmt.Errorf("create dstack dir: %w", err)
		}
		akPath := filepath.Join(currentUser.HomeDir, ".ssh", "authorized_keys")
		externalSshdManager := ssh.NewExternalSshd(sshPort, akPath)
		if err := externalSshdManager.AddAuthorizedKeys(ctx, sshAuthorizedKeys...); err != nil {
			return fmt.Errorf("add authorized keys: %w", err)
		}
		sshd = externalSshdManager
	} else {
		sshd, err = startManagedSshd(ctx, dstackDir, sshPort, sshAuthorizedKeys, sshLogLevel)
		if err != nil {
			return err
		}
	}
	defer func() {
		if err := sshd.Stop(ctx); err != nil {
			log.Error(ctx, "Error while stopping sshd", "err", err)
		}
	}()

	ex, err := executor.NewRunExecutor(tempDir, dstackDir, *currentUser, sshd)
	if err != nil {
		return fmt.Errorf("create executor: %w", err)
	}

	server, err := api.NewServer(ctx, fmt.Sprintf("%s:%d", httpAddress, httpPort), Version, ex)
	if err != nil {
		return fmt.Errorf("create server: %w", err)
	}
	log.Trace(ctx, "Starting API server", "port", httpPort)
	if err := server.Run(ctx); err != nil {
		return fmt.Errorf("server failed: %w", err)
	}

	return nil
}

// startManagedSshd prepares dstackDir and starts the sshd that is managed by the runner. Requires root.
func startManagedSshd(
	ctx context.Context, dstackDir string, sshPort int, sshAuthorizedKeys []string, sshLogLevel string,
) (ssh.SshdManager, error) {
	// NB: The Mkdir/Chown/Chmod code below relies on the fact that dstackDir path is _not_ nested (/dstack).
	// Adjust it if the path is changed to, e.g., /opt/dstack
	dstackSshDir := path.Join(dstackDir, "ssh")

	// To ensure that all components of the authorized_keys path are owned by root and no directories
	// are group or world writable, as required by sshd with "StrictModes yes" (the default value),
	// we fix `/dstack` ownership and permissions and remove `/dstack/ssh` (it will be (re)created
	// in Sshd.Prepare())
	// See: https://github.com/openssh/openssh-portable/blob/d01efaa1c9ed84fd9011201dbc3c7cb0a82bcee3/misc.c#L2257-L2272
	if err := os.Mkdir(dstackDir, 0o755); errors.Is(err, os.ErrExist) {
		if err := os.Chown(dstackDir, 0, 0); err != nil {
			return nil, fmt.Errorf("chown dstack dir: %w", err)
		}
		if err := os.Chmod(dstackDir, 0o755); err != nil {
			return nil, fmt.Errorf("chmod dstack dir: %w", err)
		}
	} else if err != nil {
		return nil, fmt.Errorf("create dstack dir: %w", err)
	}
	if err := os.RemoveAll(dstackSshDir); err != nil {
		return nil, fmt.Errorf("remove dstack ssh dir: %w", err)
	}

	sshd := ssh.NewSshd("/usr/sbin/sshd")
	if err := sshd.Prepare(ctx, dstackSshDir, sshPort, sshLogLevel); err != nil {
		return nil, fmt.Errorf("prepare sshd: %w", err)
	}
	if err := sshd.AddAuthorizedKeys(ctx, sshAuthorizedKeys...); err != nil {
		return nil, fmt.Errorf("add authorized keys: %w", err)
	}
	if err := sshd.Start(ctx); err != nil {
		return nil, fmt.Errorf("start sshd: %w", err)
	}
	return sshd, nil
}
