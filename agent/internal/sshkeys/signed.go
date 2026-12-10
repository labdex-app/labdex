package sshkeys

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"syscall"
	"time"

	"github.com/labdex-app/labdex/agent/internal/protocol"
)

// The root side doesn't take the agent's word for which keys to write: the agent's user parses
// untrusted data (process lists, container metadata), so it is a weaker boundary than the hub's
// signing key. `ssh-keys apply` reads the hub's signed job itself and checks it against what root
// pinned at install time, so only the hub can change login keys.

// PinFile is where install.sh (as root, right after enrolment) pins the hub's job-signing key and
// this host's agent id: `labdex-agent pin-hub`. credentials.json belongs to the agent's user, so
// the root side never reads it.
const PinFile = "/etc/labdex-agent/hub.json"

// LastFile remembers the newest ssh_keys.apply root ran, so an older signed job can't be replayed
// to put back keys labdex has since removed.
const LastFile = "/etc/labdex-agent/ssh-keys.last"

// Pin is PinFile.
type Pin struct {
	AgentID    string `json:"agent_id"`
	SigningKey string `json:"signing_key"`
}

type last struct {
	Issued float64  `json:"issued"`
	IDs    []string `json:"ids"` // the jobs issued in that same second
}

// rootFile reads a file only root could have written: owned by us (root, when it runs for real),
// not writable by group or others, in a folder that is the same. Links aren't followed.
func (h *Host) rootFile(p string) ([]byte, error) {
	me := uint32(os.Geteuid())
	for _, q := range []string{filepath.Dir(h.path(p)), h.path(p)} {
		st, err := os.Lstat(q)
		if err != nil {
			return nil, err
		}
		sys, ok := st.Sys().(*syscall.Stat_t)
		if !ok || sys.Uid != me || st.Mode().Perm()&0o022 != 0 || st.Mode()&os.ModeSymlink != 0 {
			return nil, fmt.Errorf("%s must belong to root and be writable only by root", p)
		}
	}
	f, err := os.OpenFile(h.path(p), os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return nil, err
	}
	defer func() { _ = f.Close() }()
	return io.ReadAll(io.LimitReader(f, maxFile))
}

// LoadPin reads PinFile.
func (h *Host) LoadPin() (Pin, error) {
	var p Pin
	raw, err := h.rootFile(PinFile)
	if errors.Is(err, os.ErrNotExist) {
		return p, fmt.Errorf("no pinned hub key in %s: run `sudo labdex-agent pin-hub` once (install.sh does it)", PinFile)
	}
	if err != nil {
		return p, err
	}
	if json.Unmarshal(raw, &p) != nil || p.AgentID == "" || p.SigningKey == "" {
		return p, fmt.Errorf("%s can't be read", PinFile)
	}
	return p, nil
}

// WritePin writes PinFile (as root) from what enrolment saved.
func (h *Host) WritePin(p Pin) error {
	if p.AgentID == "" || p.SigningKey == "" {
		return errors.New("the agent isn't enrolled: nothing to pin")
	}
	raw, _ := json.MarshalIndent(p, "", "  ")
	return h.writeRoot(PinFile, append(raw, '\n'))
}

func (h *Host) writeRoot(p string, data []byte) error {
	dir := filepath.Dir(h.path(p))
	if err := os.MkdirAll(dir, 0o755); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(dir, ".labdex-*")
	if err != nil {
		return err
	}
	defer func() { _ = os.Remove(tmp.Name()) }()
	if _, err := tmp.Write(data); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Chmod(0o644); err != nil {
		_ = tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmp.Name(), h.path(p))
}

// VerifyApply checks a signed ssh_keys.apply job the way the agent does (signature against the
// pinned key, addressed to this agent, in date, the right type), refuses one older than the last
// applied, and returns the keys it asks for. Call Applied after the keys are written.
func (h *Host) VerifyApply(r io.Reader, now time.Time) (Desired, *protocol.Envelope, error) {
	var d Desired
	pin, err := h.LoadPin()
	if err != nil {
		return d, nil, err
	}
	var msg map[string]any
	if err := json.NewDecoder(io.LimitReader(r, maxFile)).Decode(&msg); err != nil {
		return d, nil, fmt.Errorf("bad input: %v", err)
	}
	env, err := protocol.Verify(pin.SigningKey, msg, pin.AgentID, now)
	if err != nil {
		return d, nil, fmt.Errorf("the job: %v", err)
	}
	if env.Type != "ssh_keys.apply" {
		return d, nil, fmt.Errorf("the job is %s, not ssh_keys.apply", env.Type)
	}
	if l, err := h.loadLast(); err == nil {
		if env.Issued < l.Issued {
			return d, nil, errors.New("the job is older than the last one applied (replay)")
		}
		if env.Issued == l.Issued {
			for _, id := range l.IDs {
				if id == env.ID {
					return d, nil, errors.New("the job was applied already (replay)")
				}
			}
		}
	}
	raw, _ := json.Marshal(env.Params)
	if d, err = ReadDesired(bytes.NewReader(raw)); err != nil {
		return d, nil, err
	}
	return d, env, nil
}

// Applied records the job as the newest applied.
func (h *Host) Applied(env *protocol.Envelope) error {
	l, err := h.loadLast()
	if err != nil || env.Issued > l.Issued {
		l = last{Issued: env.Issued}
	}
	l.IDs = append(l.IDs, env.ID)
	raw, _ := json.Marshal(l)
	return h.writeRoot(LastFile, append(raw, '\n'))
}

func (h *Host) loadLast() (last, error) {
	var l last
	raw, err := h.rootFile(LastFile)
	if err != nil {
		return l, err
	}
	if err := json.Unmarshal(raw, &l); err != nil {
		return l, err
	}
	return l, nil
}
