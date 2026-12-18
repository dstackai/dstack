package backends

import (
	"fmt"
)

func GetBackend(backendType string) (Backend, error) {
	switch backendType {
	case "aws":
		return blockBackend{deviceResolver: NewAWSBackend()}, nil
	case "gcp":
		return blockBackend{deviceResolver: NewGCPBackend()}, nil
	case "verda":
		return verdaBackend{}, nil
	}
	return nil, fmt.Errorf("unknown backend: %q", backendType)
}
