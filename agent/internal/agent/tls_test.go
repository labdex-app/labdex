package agent

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"math/big"
	"net"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestPQConfig(t *testing.T) {
	p := filepath.Join(t.TempDir(), "agent.conf")
	_ = os.WriteFile(p, []byte("[agent]\nurl = https://hub.example.com\n"), 0o644)
	if c, err := LoadConfig(p, ""); err != nil || c.PQ != "prefer" {
		t.Fatalf("default is prefer: %+v %v", c, err)
	}
	_ = os.WriteFile(p, []byte("[agent]\npq = CNSA\n"), 0o644)
	if c, err := LoadConfig(p, ""); err != nil || c.PQ != "cnsa" {
		t.Fatalf("%+v %v", c, err)
	}
	_ = os.WriteFile(p, []byte("[agent]\npq = maybe\n"), 0o644)
	if _, err := LoadConfig(p, ""); err == nil || !strings.Contains(err.Error(), "pq must be") {
		t.Fatal(err)
	}
}

// hub is a TLS 1.3 server with the given key exchanges (nil: Go's defaults).
func hub(t *testing.T, curves []tls.CurveID) (addr string, ca string) {
	t.Helper()
	k, _ := ecdsa.GenerateKey(elliptic.P384(), rand.Reader)
	tpl := &x509.Certificate{SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "hub"}, DNSNames: []string{"localhost"},
		NotBefore: time.Now().Add(-time.Minute), NotAfter: time.Now().Add(time.Hour), IsCA: true, BasicConstraintsValid: true,
		KeyUsage: x509.KeyUsageDigitalSignature | x509.KeyUsageCertSign, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}}
	der, err := x509.CreateCertificate(rand.Reader, tpl, tpl, &k.PublicKey, k)
	if err != nil {
		t.Fatal(err)
	}
	ca = filepath.Join(t.TempDir(), "ca.pem")
	_ = os.WriteFile(ca, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), 0o644)
	ln, err := tls.Listen("tcp", "127.0.0.1:0", &tls.Config{Certificates: []tls.Certificate{{Certificate: [][]byte{der}, PrivateKey: k}},
		CurvePreferences: curves, MaxVersion: tls.VersionTLS13})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = ln.Close() })
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			_ = c.(*tls.Conn).Handshake()
			_ = c.Close()
		}
	}()
	return strings.Replace(ln.Addr().String(), "127.0.0.1", "localhost", 1), ca
}

func dial(t *testing.T, pq, addr, ca string, maxVersion uint16) (map[string]any, error) {
	t.Helper()
	c := &Config{CAFile: ca, StateDir: t.TempDir(), PQ: pq}
	cfg, err := c.TLS()
	if err != nil {
		t.Fatal(err)
	}
	if maxVersion != 0 {
		cfg.MaxVersion = maxVersion
	}
	conn, err := tls.Dial("tcp", addr, cfg)
	if err != nil {
		return nil, err
	}
	defer conn.Close()
	cs := conn.ConnectionState()
	return TLSInfo(&cs), nil
}

func TestLinkTLS(t *testing.T) {
	addr, ca := hub(t, nil)
	info, err := dial(t, "prefer", addr, ca, 0)
	if err != nil || info["version"] != "TLS 1.3" || info["pq"] != true {
		t.Fatalf("a modern hub: hybrid post-quantum on TLS 1.3: %v %v", info, err)
	}
	// go.mod's go line sets the GODEBUG defaults: below go 1.26 SecP384r1MLKEM1024 isn't offered
	if info["group"] != "SecP384r1MLKEM1024" && info["group"] != "X25519MLKEM768" {
		t.Fatalf("group %v", info["group"])
	}
	if _, err := dial(t, "cnsa", addr, ca, 0); err == nil {
		t.Fatal("cnsa: no pure ML-KEM-1024 on a hub with Go's defaults (it has to be switched on there)")
	}
	cnsa, cnsaCA := hub(t, []tls.CurveID{tls.MLKEM1024, tls.X25519MLKEM768, tls.X25519})
	if info, err := dial(t, "cnsa", cnsa, cnsaCA, 0); err != nil || info["group"] != "MLKEM1024" {
		t.Fatalf("cnsa: pure ML-KEM-1024: %v %v", info, err)
	}

	old, oldCA := hub(t, []tls.CurveID{tls.X25519, tls.CurveP256})
	if info, err := dial(t, "prefer", old, oldCA, 0); err != nil || info["pq"] != false {
		t.Fatalf("prefer falls back to classical: %v %v", info, err)
	}
	if _, err := dial(t, "require", old, oldCA, 0); err == nil {
		t.Fatal("require refuses a hub without ML-KEM")
	}
}

func TestLinkNeedsTLS13(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	k, _ := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	tpl := &x509.Certificate{SerialNumber: big.NewInt(1), NotBefore: time.Now(), NotAfter: time.Now().Add(time.Hour)}
	der, _ := x509.CreateCertificate(rand.Reader, tpl, tpl, &k.PublicKey, k)
	srv := tls.NewListener(ln, &tls.Config{Certificates: []tls.Certificate{{Certificate: [][]byte{der}, PrivateKey: k}}, MaxVersion: tls.VersionTLS12})
	go func() {
		c, err := srv.Accept()
		if err == nil {
			_ = c.(*tls.Conn).Handshake()
			_ = c.Close()
		}
	}()
	cfg, _ := (&Config{StateDir: t.TempDir()}).TLS()
	cfg.InsecureSkipVerify = true
	if _, err := tls.Dial("tcp", ln.Addr().String(), cfg); err == nil {
		t.Fatal("a TLS 1.2 hub is refused")
	}
}

func TestTLSInfoNoTLS(t *testing.T) {
	if len(TLSInfo(nil)) != 0 {
		t.Fatal("no TLS: empty")
	}
}
