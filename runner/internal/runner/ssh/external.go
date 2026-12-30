package ssh

import (
	"bufio"
	"context"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

// ExternalSshd implements SshdManager for an SSH server that is not managed by the runner,
// e.g., in containers where the platform provides its own SSH server and the runner cannot
// start one because it does not run as root. The runner only authorizes keys by appending
// them to the user's authorized_keys file.
type ExternalSshd struct {
	port   int
	akPath string
	akMu   sync.Mutex
}

func NewExternalSshd(port int, authorizedKeysPath string) *ExternalSshd {
	return &ExternalSshd{port: port, akPath: authorizedKeysPath}
}

func (d *ExternalSshd) Port() int {
	return d.port
}

func (d *ExternalSshd) Start(context.Context) error {
	return nil
}

func (d *ExternalSshd) Stop(context.Context) error {
	return nil
}

func (d *ExternalSshd) AddAuthorizedKeys(_ context.Context, authorizedKeys ...string) error {
	d.akMu.Lock()
	defer d.akMu.Unlock()

	if err := os.MkdirAll(filepath.Dir(d.akPath), 0o700); err != nil {
		return fmt.Errorf("create authorized_keys dir: %w", err)
	}
	existing, err := readLines(d.akPath)
	if err != nil {
		return err
	}
	file, err := os.OpenFile(d.akPath, os.O_RDWR|os.O_APPEND|os.O_CREATE, 0o600)
	if err != nil {
		return fmt.Errorf("open authorized_keys: %w", err)
	}
	defer file.Close()
	if err := terminateLastLine(file); err != nil {
		return err
	}
	for _, key := range authorizedKeys {
		key = strings.TrimSpace(key)
		if _, ok := existing[key]; ok {
			continue
		}
		if _, err := fmt.Fprintln(file, key); err != nil {
			return fmt.Errorf("write authorized_keys: %w", err)
		}
		existing[key] = struct{}{}
	}
	return file.Close()
}

// terminateLastLine adds a newline if the file does not end with one,
// so that the next key does not get glued to the last line.
func terminateLastLine(file *os.File) error {
	info, err := file.Stat()
	if err != nil {
		return fmt.Errorf("stat authorized_keys: %w", err)
	}
	if info.Size() == 0 {
		return nil
	}
	last := make([]byte, 1)
	if _, err := file.ReadAt(last, info.Size()-1); err != nil {
		return fmt.Errorf("read authorized_keys: %w", err)
	}
	if last[0] != '\n' {
		if _, err := file.WriteString("\n"); err != nil {
			return fmt.Errorf("write authorized_keys: %w", err)
		}
	}
	return nil
}

// readLines returns the set of non-empty lines. A missing file is not an error.
func readLines(path string) (map[string]struct{}, error) {
	lines := make(map[string]struct{})
	file, err := os.Open(path)
	if os.IsNotExist(err) {
		return lines, nil
	}
	if err != nil {
		return nil, fmt.Errorf("open authorized_keys: %w", err)
	}
	defer file.Close()
	scanner := bufio.NewScanner(file)
	for scanner.Scan() {
		if line := strings.TrimSpace(scanner.Text()); line != "" {
			lines[line] = struct{}{}
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, fmt.Errorf("read authorized_keys: %w", err)
	}
	return lines, nil
}
