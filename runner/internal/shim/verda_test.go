package shim

import (
	"context"
	"testing"

	"github.com/stretchr/testify/require"
)

func TestVerdaSFS(t *testing.T) {
	source := "nfs.fin-03.datacrunch.io:volume-abcd"
	for _, volume := range []VolumeInfo{
		{Name: "models", NFSSource: source, InitFs: true},
		{Name: "../models", NFSSource: source},
		{Name: "models", NFSSource: "host:/tmp"},
		{Name: "models", NFSSource: source + "; true"},
	} {
		volume.Backend = "verda"
		err := prepareVolumes(context.Background(), TaskConfig{Volumes: []VolumeInfo{volume}})
		require.ErrorContains(t, err, "invalid Verda shared filesystem")
	}

	err := prepareVolumes(context.Background(), TaskConfig{
		Volumes: []VolumeInfo{{Backend: "verda", Name: "models"}},
	})
	require.ErrorContains(t, err, `unknown backend: "verda"`)
}
