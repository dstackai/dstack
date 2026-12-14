package ssh

import (
	"context"
	"os"
	"path/filepath"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestExternalSshdAddAuthorizedKeys(t *testing.T) {
	akPath := filepath.Join(t.TempDir(), ".ssh", "authorized_keys")
	d := NewExternalSshd(22, akPath)
	ctx := context.Background()

	require.NoError(t, d.Start(ctx))
	require.NoError(t, d.AddAuthorizedKeys(ctx, "ssh-ed25519 AAA first", "ssh-ed25519 BBB second"))
	// Adding a key twice must not duplicate the line
	require.NoError(t, d.AddAuthorizedKeys(ctx, "ssh-ed25519 AAA first"))
	require.NoError(t, d.Stop(ctx))

	content, err := os.ReadFile(akPath)
	require.NoError(t, err)
	require.Equal(t, "ssh-ed25519 AAA first\nssh-ed25519 BBB second\n", string(content))
	info, err := os.Stat(akPath)
	require.NoError(t, err)
	require.Equal(t, os.FileMode(0o600), info.Mode().Perm())
	dirInfo, err := os.Stat(filepath.Dir(akPath))
	require.NoError(t, err)
	require.Equal(t, os.FileMode(0o700), dirInfo.Mode().Perm())
}

func TestExternalSshdPreservesExistingKeys(t *testing.T) {
	akPath := filepath.Join(t.TempDir(), "authorized_keys")
	require.NoError(t, os.WriteFile(akPath, []byte("ssh-ed25519 OLD user"), 0o600))
	d := NewExternalSshd(22, akPath)

	require.NoError(t, d.AddAuthorizedKeys(context.Background(), "ssh-ed25519 NEW dstack"))

	content, err := os.ReadFile(akPath)
	require.NoError(t, err)
	require.Equal(t, "ssh-ed25519 OLD user\nssh-ed25519 NEW dstack\n", string(content))
}

func TestExternalSshdPort(t *testing.T) {
	require.Equal(t, 2222, NewExternalSshd(2222, "/nonexistent").Port())
}
