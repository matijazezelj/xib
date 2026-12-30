package cli

import "testing"

func TestVersion(t *testing.T) {
	for from, want := range map[string]string{
		"v0.1.1":                               "0.1.1",
		"v0.1.1+dirty":                         "0.1.1+dirty",
		"v0.2.0-rc.1":                          "0.2.0-rc.1",
		"v0.2.0-rc.1+dirty":                    "0.2.0-rc.1+dirty",
		"v0.1.2-0.20260102030405-0123456789ab": "dev-0123456789ab",
		"v0.1.2-0.20260102030405-0123456789ab+dirty": "dev-0123456789ab+dirty",
		"v0.2.0-rc.1.0.20260102030405-0123456789ab":  "dev-0123456789ab",
		"v0.0.0-20260102030405-0123456789ab":         "dev-0123456789ab",
		"(devel)":                                    "dev",
		"":                                           "dev",
	} {
		if got := fromBuild(from); got != want {
			t.Errorf("%q: got %q, want %q", from, got, want)
		}
	}
	defer func(v string) { Version = v }(Version)
	Version = "1.2.3-custom"
	if code, out := iab(t, "version"); code != OK || out != "iab 1.2.3-custom\n" {
		t.Errorf("a version set by the linker: %d %q", code, out)
	}
	if code, out := iab(t, "--version"); code != OK || out != "iab version 1.2.3-custom\n" {
		t.Errorf("a version set by the linker: %d %q", code, out)
	}
}
