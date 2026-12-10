package sshkeys

import (
	"bytes"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/base64"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

type hub struct {
	pub  string
	priv ed25519.PrivateKey
}

func newHub(t *testing.T) hub {
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	return hub{base64.StdEncoding.EncodeToString(pub), priv}
}

// job is a message as the hub sends it: the signed text, and its signature.
func (h hub) job(t *testing.T, env map[string]any) []byte {
	t.Helper()
	text, _ := json.Marshal(env)
	msg, _ := json.Marshal(map[string]any{"t": "job", "alg": "ed25519", "job": string(text),
		"sig": base64.StdEncoding.EncodeToString(ed25519.Sign(h.priv, text))})
	return msg
}

func applyEnv(id string, issued time.Time, params map[string]any) map[string]any {
	return map[string]any{"v": 1, "id": id, "agent": "0000abcd", "host": "srv", "type": "ssh_keys.apply",
		"params": params, "issued": issued.Unix(), "expires": issued.Add(time.Hour).Unix(), "by": "mike"}
}

func with(env map[string]any, k string, v any) map[string]any {
	env[k] = v
	return env
}

func TestTheRootSideVerifiesTheHubsSignature(t *testing.T) {
	h := testHost(t)
	key := edKey(t, "alice")
	params := map[string]any{"users": map[string]any{"admin": []any{key}}}
	real, other := newHub(t), newHub(t)
	now := time.Now()

	// nothing pinned yet: refused, with what to do
	if _, _, err := h.VerifyApply(bytes.NewReader(real.job(t, applyEnv("j1", now, params))), now); err == nil ||
		!strings.Contains(err.Error(), "pin-hub") {
		t.Fatalf("no pin: %v", err)
	}
	if err := h.WritePin(Pin{AgentID: "0000abcd", SigningKey: real.pub}); err != nil {
		t.Fatal(err)
	}
	refused := map[string][]byte{
		"what the agent's user wrote itself": []byte(`{"users": {"admin": ["` + key + `"]}}`),
		"signed by someone else":             other.job(t, applyEnv("j1", now, params)),
		"for another agent":                  real.job(t, with(applyEnv("j1", now, params), "agent", "0000beef")),
		"another job type":                   real.job(t, with(applyEnv("j1", now, params), "type", "ssh_keys.report")),
		"expired":                            real.job(t, applyEnv("j1", now.Add(-3*time.Hour), params)),
	}
	for name, input := range refused {
		if _, _, err := h.VerifyApply(bytes.NewReader(input), now); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	d, env, err := h.VerifyApply(bytes.NewReader(real.job(t, applyEnv("j1", now, params))), now)
	if err != nil || d.Users["admin"][0] != key {
		t.Fatalf("a good job: %v %+v", err, d)
	}
	if _, err := h.Apply(d, []string{"admin"}); err != nil {
		t.Fatal(err)
	}
	if err := h.Applied(env); err != nil {
		t.Fatal(err)
	}
	// the same job again, or an older one, can't put back keys labdex has since removed
	for name, input := range map[string][]byte{
		"the same job": real.job(t, applyEnv("j1", now, params)),
		"an older one": real.job(t, applyEnv("j0", now.Add(-time.Minute), params)),
	} {
		if _, _, err := h.VerifyApply(bytes.NewReader(input), now); err == nil || !strings.Contains(err.Error(), "replay") {
			t.Errorf("%s: %v", name, err)
		}
	}
	// another job from the same second is fine
	if _, _, err := h.VerifyApply(bytes.NewReader(real.job(t, applyEnv("j2", now, params))), now); err != nil {
		t.Errorf("a newer job in the same second: %v", err)
	}
}

func TestThePinMustBeRootsOwn(t *testing.T) {
	h := testHost(t)
	if err := h.WritePin(Pin{AgentID: "0000abcd", SigningKey: "x"}); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(filepath.Join(h.Root, PinFile), 0o666); err != nil {
		t.Fatal(err)
	}
	if _, err := h.LoadPin(); err == nil || !strings.Contains(err.Error(), "only by root") {
		t.Fatalf("a writable pin file: %v", err)
	}
	if err := h.WritePin(Pin{}); err == nil {
		t.Error("pinned nothing")
	}
}
