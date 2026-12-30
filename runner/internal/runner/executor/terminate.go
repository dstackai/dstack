package executor

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"slices"
	"strconv"
	"syscall"
	"time"

	"golang.org/x/sys/unix"

	"github.com/dstackai/dstack/runner/internal/common/log"
)

// sessionPollInterval is how often the job's session is re-examined while waiting for it to
// empty out between termination stages.
const sessionPollInterval = 100 * time.Millisecond

// terminateSession stops whatever is left of the job, in stages timed from the stop request: it
// gives the session stopDuration to empty out, warns it with SIGHUP hupLead before the end, and
// sends SIGKILL at the end. A stop duration shorter than twice hupLead leaves no room for the
// warning, so SIGHUP is skipped; a zero one kills the job right away, without asking it to stop,
// since a shutdown racing SIGKILL could not finish anyway; a negative one means the job is never
// killed.
//
// The job is asked to stop by its stop commands, if it has any, or else by interruptJob, through
// the terminal, which the line discipline delivers to the terminal's foreground process group
// alone. Anything the job moved elsewhere -- a `cmd &` job, which job control puts in a process
// group of its own -- never sees that interrupt, and neither does the SIGHUP the kernel sends to
// the foreground group when the session leader exits. The stop commands may well leave some of
// the job's processes alone too.
//
// The stop commands replace the interrupt, and leave the stages above as they are. If they fail
// before the stop duration ends, the job is interrupted after all, with whatever time is left.
// The job is stopped once both its session and the stop commands are done, so the stop commands
// may go on after the job exits, until the stop duration ends: they may be waiting for the job to
// exit to clean up after it. SIGKILL at the end goes to the stop commands' session as well,
// which also clears whatever they left running.
func (ex *RunExecutor) terminateSession(ctx context.Context, job *exec.Cmd, ptm *os.File, output io.Writer) {
	ex.mu.RLock()
	stopDuration, hupLead := ex.stopDuration, ex.hupLead
	ex.mu.RUnlock()
	jobSid := job.Process.Pid

	// The stop may come just as the job ends on its own, leaving nothing to stop. A session that
	// has emptied out stays empty: only a process already in it could add another.
	if len(sessionPids(jobSid)) == 0 {
		return
	}
	if stopDuration == 0 {
		pids := signalSession(jobSid, unix.SIGKILL)
		log.Info(ctx, "Killing the job, sent SIGKILL", "stop_duration", stopDuration, "pids", pids)
		return
	}
	// The zero time means no such stage
	var hupAt, killAt time.Time
	if stopDuration < 0 {
		log.Info(ctx, "Stopping the job", "stop_duration", "off")
	} else {
		log.Info(ctx, "Stopping the job", "stop_duration", stopDuration)
		killAt = time.Now().Add(stopDuration)
		if stopDuration >= 2*hupLead {
			hupAt = killAt.Add(-hupLead)
		}
	}

	stop := ex.askJobToStop(ctx, job, ptm, output)
	// Nil once the stop commands have exited, or if there are none
	var stopExited <-chan struct{}
	if stop != nil {
		defer stop.closeTerminal(ex.logsDrainDelay)
		stopExited = stop.exited
	}

	ticker := time.NewTicker(sessionPollInterval)
	defer ticker.Stop()
	for {
		jobRunning := len(sessionPids(jobSid)) > 0
		if !jobRunning && stopExited == nil {
			return
		}
		now := time.Now()
		if !killAt.IsZero() && !now.Before(killAt) {
			break
		}
		if jobRunning && !hupAt.IsZero() && !now.Before(hupAt) {
			hupAt = time.Time{}
			if pids := hangUpSession(jobSid); len(pids) > 0 {
				log.Warning(ctx, "Processes still running shortly before the stop duration ends, sent SIGHUP", "pids", pids)
			}
		}
		select {
		case <-stopExited:
			stopExited = nil
			stop.handleExit(ctx, jobSid, ptm)
		case <-ticker.C:
		}
	}

	if pids := signalSession(jobSid, unix.SIGKILL); len(pids) > 0 {
		log.Error(ctx, "Processes still running after the stop duration, sent SIGKILL", "pids", pids)
	}
	if stop == nil {
		return
	}
	// Even if the stop commands have exited, they may have left processes running
	if pids := signalSession(stop.sid, unix.SIGKILL); len(pids) > 0 {
		log.Error(ctx, "Processes of the stop commands still running after the stop duration, sent SIGKILL", "pids", pids)
	}
	if stopExited != nil {
		<-stopExited
	}
}

// askJobToStop runs the job's stop commands, if it has any, and interrupts the job otherwise, or
// if they cannot be started. It returns the run of the stop commands, or nil if there is none.
func (ex *RunExecutor) askJobToStop(ctx context.Context, job *exec.Cmd, ptm *os.File, output io.Writer) *stopCommands {
	if len(ex.jobSpec.StopCommands) == 0 {
		tryInterruptJob(ctx, ptm)
		return nil
	}
	stop, err := startStopCommands(ctx, job, ex.jobSpec.StopCommands, output)
	if err != nil {
		log.Warning(ctx, "Failed to run the stop commands, interrupting the job", "err", err)
		tryInterruptJob(ctx, ptm)
		return nil
	}
	log.Info(ctx, "Running the stop commands", "pid", stop.sid)
	return stop
}

// stopCommands is a run of the job's stop commands, see startStopCommands.
type stopCommands struct {
	// sid is the session the stop commands run in: the pid of the shell that runs them.
	sid int
	// exited is closed once the shell has exited. From then on, err is its exit error.
	exited chan struct{}
	err    error

	ptm      *os.File
	copyDone chan error
}

// startStopCommands starts the job's stop commands the way the job itself was started: as the
// same user, in the same directory, with the same environment, and on a terminal of their own,
// since the server runs them under an interactive shell as well. The environment also has
// DSTACK_JOB_PID, the pid of the job process, which is also the job's session id.
//
// Their own terminal also gives them a session of their own. Otherwise, signalling the job's
// session would reach the stop commands too, and the job would not be done until they were.
//
// Their output goes to the job's output. Every writer behind it is safe for concurrent use.
//
// ctx is cancelled by the time the job is stopped, since that is how a stop is requested. The
// stop commands are not tied to it: terminateSession kills them when the stop duration ends.
func startStopCommands(ctx context.Context, job *exec.Cmd, argv []string, output io.Writer) (*stopCommands, error) {
	cmd := exec.CommandContext(context.WithoutCancel(ctx), argv[0], argv[1:]...)
	cmd.Dir = job.Dir
	// Should the job's environment have DSTACK_JOB_PID already, the last value wins
	cmd.Env = append(slices.Clone(job.Env), "DSTACK_JOB_PID="+strconv.Itoa(job.Process.Pid))
	if job.SysProcAttr != nil && job.SysProcAttr.Credential != nil {
		cmd.SysProcAttr = &syscall.SysProcAttr{Credential: job.SysProcAttr.Credential}
	}
	ptm, err := startCommand(cmd)
	if err != nil {
		return nil, err
	}
	s := &stopCommands{
		sid:      cmd.Process.Pid,
		exited:   make(chan struct{}),
		ptm:      ptm,
		copyDone: make(chan error, 1),
	}
	go func() {
		_, copyErr := io.Copy(output, ptm)
		s.copyDone <- copyErr
	}()
	go func() {
		s.err = cmd.Wait()
		close(s.exited)
	}()
	return s, nil
}

// handleExit falls back to interrupting the job if the stop commands failed while it is still
// running, and hangs up on whatever the stop commands left running, as the job's own end does.
func (s *stopCommands) handleExit(ctx context.Context, jobSid int, ptm *os.File) {
	switch {
	case s.err == nil:
		log.Info(ctx, "The stop commands finished")
	case len(sessionPids(jobSid)) > 0:
		log.Warning(ctx, "The stop commands failed, interrupting the job", "err", s.err)
		tryInterruptJob(ctx, ptm)
	default:
		log.Warning(ctx, "The stop commands failed", "err", s.err)
	}
	if pids := hangUpSession(s.sid); len(pids) > 0 {
		log.Info(ctx, "Processes still running after the stop commands finished, sent SIGHUP", "pids", pids)
	}
}

// closeTerminal waits for the rest of the stop commands' output and closes their terminal. As
// with the job's (see finishOutputCopy), something they left running may hold the terminal open,
// so the output is waited for at most drainDelay.
func (s *stopCommands) closeTerminal(drainDelay time.Duration) {
	select {
	case <-s.copyDone:
	case <-time.After(drainDelay):
		_ = s.ptm.Close()
		<-s.copyDone
	}
	_ = s.ptm.Close()
}

// tryInterruptJob interrupts the job, see interruptJob. A failure is only logged: SIGHUP and
// SIGKILL follow regardless.
func tryInterruptJob(ctx context.Context, ptm *os.File) {
	if err := interruptJob(ptm); err != nil {
		log.Warning(ctx, "Failed to interrupt the job", "err", err)
	}
}

// interruptJob asks the job to stop the way Ctrl-C does. Writing the terminal's INTR character
// to the pty master makes the line discipline raise SIGINT in the terminal's foreground process
// group -- the command the shell is currently running, together with everything sharing its
// process group.
//
// Signalling cmd.Process reaches the wrong process instead. The server runs commands under
// `sh -i -c`, and an interactive shell turns on job control, which puts the job in a process
// group of its own, while the shell ignores SIGINT for as long as it is waiting for that job.
// The signal reached neither, so nothing stopped the job until WaitDelay expired and SIGKILL
// went to the shell alone.
//
// The job may still ignore this: a program that puts the terminal in raw mode clears ISIG, and
// the INTR character then delivers no signal at all. SIGHUP and SIGKILL stay the backstop.
func interruptJob(ptm *os.File) error {
	// The master is pollable (see openPty), so a deadline is honoured here. Without one, a job
	// that never reads its stdin could fill the terminal's input buffer and block this write
	// indefinitely -- and terminateSession with it, which would never get to SIGKILL.
	if err := ptm.SetWriteDeadline(time.Now().Add(intrWriteTimeout)); err != nil {
		return fmt.Errorf("set INTR write deadline: %w", err)
	}
	defer func() { _ = ptm.SetWriteDeadline(time.Time{}) }()

	if _, err := ptm.Write([]byte{intrChar}); err != nil {
		if isPtyError(err) || errors.Is(err, os.ErrClosed) {
			// The terminal is gone, so the job is gone with it
			return nil
		}
		return fmt.Errorf("write INTR: %w", err)
	}
	return nil
}

// hangUpSession tells everything still running in session sid that its terminal is going away.
//
// SIGHUP is what a terminal hangup delivers, and an idle shell exits on it. SIGCONT follows
// because a stopped process would not act on the SIGHUP until something resumes it -- SIGKILL
// and SIGCONT are the only signals that reach a stopped process.
func hangUpSession(sid int) []int {
	pids := signalSession(sid, unix.SIGHUP)
	signalSession(sid, unix.SIGCONT)
	return pids
}

// signalSession sends sig to every live process in session sid, and reports which ones it
// reached. The wrapper shell is one of them, and so is anything the job backgrounded -- which
// never saw the interrupt at all, rather than having declined to act on it.
//
// The processes are enumerated rather than signalled as a group: under job control the job does
// not share the shell's process group, so there is no one group to signal, and kill(2) has no
// session-wide form. A session is the right scope because a child inherits its parent's session
// id, and only setsid() changes it.
func signalSession(sid int, sig unix.Signal) []int {
	pids := sessionPids(sid)
	signalled := make([]int, 0, len(pids))
	for _, pid := range pids {
		if err := unix.Kill(pid, sig); err == nil {
			signalled = append(signalled, pid)
		}
	}
	return signalled
}

// sessionPids returns the live processes in session sid. Zombies are left out: they have
// already exited and only await reaping, so counting them would keep the session looking busy
// forever.
func sessionPids(sid int) []int {
	entries, err := os.ReadDir("/proc")
	if err != nil {
		return nil
	}
	self := os.Getpid()
	var pids []int
	for _, entry := range entries {
		pid, err := strconv.Atoi(entry.Name())
		if err != nil || pid == self || pid == 1 {
			continue
		}
		if procSid, err := unix.Getsid(pid); err != nil || procSid != sid {
			continue
		}
		if state, ok := procState(pid); !ok || state == 'Z' {
			continue
		}
		pids = append(pids, pid)
	}
	return pids
}

// procState returns the process state character from /proc/<pid>/stat.
func procState(pid int) (byte, bool) {
	data, err := os.ReadFile(fmt.Sprintf("/proc/%d/stat", pid))
	if err != nil {
		return 0, false
	}
	// The command name field is parenthesized and may itself contain spaces and parentheses,
	// so the state is the first field after the last ')'.
	end := bytes.LastIndexByte(data, ')')
	if end < 0 || end+2 >= len(data) {
		return 0, false
	}
	return data[end+2], true
}
