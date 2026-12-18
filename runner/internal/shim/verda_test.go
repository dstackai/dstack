package shim

import (
	"context"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestVerdaSFS(t *testing.T) {
	source := "nfs.fin-03.datacrunch.io:volume-abcd"
	require.True(t, verdaSource.MatchString(source))
	for _, volume := range []VolumeInfo{
		{Name: "models", NFSSource: source, InitFs: true},
		{Name: "../models", NFSSource: source},
		{Name: "models", NFSSource: "host:/tmp"},
		{Name: "models", NFSSource: source + "; true"},
		{Name: "models"},
	} {
		volume.Backend = "verda"
		err := prepareVolumes(context.Background(), TaskConfig{Volumes: []VolumeInfo{volume}})
		require.ErrorContains(t, err, "invalid Verda shared filesystem")
	}
}
