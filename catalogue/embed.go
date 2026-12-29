// Package catalogue holds the product manifests and dashboards that ship inside iab.
// Refresh it with: go run ./tools/catalogue -repos DIR
package catalogue

import "embed"

//go:embed */in-a-box.yaml */*/*
var FS embed.FS
