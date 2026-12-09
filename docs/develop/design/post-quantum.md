# Design: post-quantum cryptography on the agent link

Status: **step 1 built** (key exchange, TLS 1.3, visibility, P-384, the `alg` field). Signatures
are still classical; the later steps below need decisions.

## 1. Why

A quantum computer that can break elliptic curves would let someone decrypt TLS traffic they
recorded years earlier ("harvest now, decrypt later"). The agent link carries enrolment keys, job
results, discovery data and the SSH sessions Ansible runs through the agent. So **key exchange**
has to be post-quantum now. **Signatures** only need to be post-quantum before such a computer
exists, because a forged signature is useful only at the moment it is checked.

The benchmark is NSA's CNSA 2.0 (CNSSP 15, released March 2025; FAQ v2.1 December 2024). It asks
for ML-KEM-1024, ML-DSA-87, AES-256 and SHA-384, with TLS 1.3 only, and it doesn't require
hybrids. On 2 December 2026 NSA advised starting the move at once. CNSA 2.0 binds US national
security systems, not homelabs. labdex follows it where that costs little, and says where it
doesn't.

## 2. What step 1 does

| | Before | Now |
| --- | --- | --- |
| TLS version | 1.2 or newer | **1.3 only**, in both agents and the spec |
| Go agent key exchange | Go's defaults, pinned to Go 1.24 by `go.mod` (`X25519MLKEM768` and classical) | `go 1.27`: also `SecP256r1MLKEM768` and `SecP384r1MLKEM1024`; `agent.conf pq` = `prefer`, `require` or `cnsa` (pure `MLKEM1024`) |
| Python agent | OpenSSL's defaults | the same, plus `pq` (`require`/`cnsa` need Python 3.15 and OpenSSL 3.5) |
| Visibility | none | `hello` carries `tls` (version, group, cipher, pq); the Agents page and the Agent tab show it |
| Hub policy | none | `LABDEX_AGENT_PQ=required` closes links without post-quantum key exchange (4496) and makes SSH through the pipe post-quantum only |
| Agent CA | P-256, SHA-256, 20 years | new CAs P-384, SHA-384, 10 years; an existing CA stays |
| Client certificates | P-256 key, SHA-256 | P-384 key and request; signed with SHA-384 by a P-384 CA |
| Job signatures | Ed25519 | Ed25519, and the message names it in `alg` |
| SSH in the pipe | OpenSSH defaults | the same; with `required`, `KexAlgorithms` = the post-quantum ones this `ssh` knows, `Ciphers=aes256-gcm@openssh.com` |

`go 1.27` matters on its own: the `go` line in `go.mod` sets the GODEBUG defaults, so building
with a newer Go doesn't turn on newer TLS defaults. `MLKEM1024` arrived in Go 1.27.

The agent reports what it saw, not what labdex's own server saw. The leg that crosses networks is
the agent's: with a proxy in front, labdex never sees that handshake. The report comes from an
authenticated agent; a compromised agent could lie about it. That only weakens its own link.

## 3. Why `alg` sits outside the signed text

`alg` only says how to check. The agent checks with the key it pinned at enrolment, so a message
can't choose a weaker key. When a second algorithm arrives, the agent pins the algorithm with the
key and refuses any other `alg`. Then stripping `alg` (an older-hub message) can't downgrade
either. Today `ed25519` is the only value, and anything else is `unknown signature algorithm`.

## 4. Later steps: decisions for Mike

1. **Replace an existing P-256 agent CA.** New installs get P-384. An existing CA keeps signing
   P-384 leaves with SHA-256. Replacing it means a second CA trusted next to the old one, new
   certificates over the link (`renew`), then dropping the old one. TODO: worth doing, and when?
2. **Post-quantum job signatures (ML-DSA-87).** Needs ML-DSA in pyca/cryptography (hub, Python
   agent) and in the Go standard library or a vetted package, plus `credentials.json` holding the
   algorithm with the key and a re-pin at enrolment or over the link. TODO: check library support
   before choosing a date; consider dropping the Python agent first.
3. **Post-quantum certificates on the link (ML-DSA in X.509).** Waits for TLS libraries and
   proxies to support ML-DSA certificates. Until then, mTLS stays classical. That is
   acceptable, because it is authentication, not secrecy.
4. **SSH certificates** (Ansible CA, the design in [ssh-certificates.md](ssh-certificates.md)):
   OpenSSH has no post-quantum signatures yet. Revisit when it does.
5. **Default to `required`?** It refuses classical links and older agents. TODO: make it the
   default once the Agents page shows every link post-quantum.
6. **Pure ML-KEM-1024 everywhere** (`pq = cnsa` by default) needs every proxy to switch it on.
   Keep it opt-in.
