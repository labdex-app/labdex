// labdex-agent: the labdex host agent, one outgoing link to the hub, signed jobs only.
//
//	labdex-agent enrol --url https://lantern.example.net --token <one-time token>
//	labdex-agent run                 # what the systemd service runs
//	labdex-agent health              # exit 0 while the hub answered in the last two minutes
//	labdex-agent sudoers [--user U]  # the sudo rules for this host's capabilities
//	labdex-agent show facts|discovery|patches|metrics   # run a read-only collector here, nothing sent
//	labdex-agent ssh-keys report|apply   # as root, through the agent's sudo rules (ssh_keys jobs)
//	labdex-agent pin-hub             # as root, after enrol: pin the hub's key for the root side
//
// The contract with the hub is docs/develop/agent-protocol.md.
package main

import (
	"bufio"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/labdex-app/labdex/agent/internal/agent"
	"github.com/labdex-app/labdex/agent/internal/discovery"
	"github.com/labdex-app/labdex/agent/internal/host"
	"github.com/labdex-app/labdex/agent/internal/patch"
	"github.com/labdex-app/labdex/agent/internal/runner"
	"github.com/labdex-app/labdex/agent/internal/sshkeys"
)

const usage = `usage: labdex-agent [--config FILE] [--version] {enrol,run,health,sudoers,show,ssh-keys,pin-hub} ...

The labdex agent: one outgoing link to the hub, signed jobs only.

  enrol --url URL --token TOKEN   swap a one-time token for this host's key (--token - reads stdin)
  run                             keep the link to the hub and run its jobs
  health                          exit 0 while the hub answered in the last two minutes
  sudoers [--user USER]           print the sudo rules for this host's capabilities
  show facts|discovery|patches|metrics   run a read-only job here and print it (nothing is sent)
  ssh-keys report                 as root: print which keys may log in as which user
  ssh-keys apply                  as root: write the keys of the hub's signed job on stdin (needs ssh_keys in allow)
  pin-hub                         as root, after enrol: pin the hub's job-signing key and the agent id
                                  in /etc/labdex-agent/hub.json, where the agent's user can't change them
`

func main() { os.Exit(run(os.Args[1:], os.Stdin, os.Stdout, os.Stderr)) }

func run(args []string, stdin io.Reader, stdout, stderr io.Writer) int {
	top := flag.NewFlagSet("labdex-agent", flag.ContinueOnError)
	top.SetOutput(stderr)
	top.Usage = func() { fmt.Fprint(stderr, usage) }
	config := top.String("config", agent.ConfigPath, "the config file")
	version := top.Bool("version", false, "print the version")
	if err := top.Parse(args); err != nil {
		return 2
	}
	if *version {
		fmt.Fprintln(stdout, agent.Version)
		return 0
	}
	rest := top.Args()
	if len(rest) == 0 {
		top.Usage()
		return 2
	}
	cmd, rest := rest[0], rest[1:]
	sub := flag.NewFlagSet(cmd, flag.ContinueOnError)
	sub.SetOutput(stderr)
	url := sub.String("url", "", "the hub's URL")
	token := sub.String("token", "", "the one-time enrolment token, or LABDEX_AGENT_TOKEN, or - to read it from stdin")
	allowHTTP := sub.Bool("allow-http", false, "") // tests against a local hub
	user := sub.String("user", "labdex-agent", "the agent's user")
	if err := sub.Parse(rest); err != nil {
		return 2
	}
	cfg, err := agent.LoadConfig(*config, *url)
	if err != nil {
		fmt.Fprintln(stderr, err)
		return 2
	}
	switch cmd {
	case "enrol":
		t := *token
		if t == "" {
			t = os.Getenv("LABDEX_AGENT_TOKEN")
		}
		if t == "-" {
			line, _ := bufio.NewReader(stdin).ReadString('\n')
			t = strings.TrimSpace(line)
		}
		if t == "" {
			fmt.Fprintln(stderr, "labdex-agent enrol: give --token (or LABDEX_AGENT_TOKEN)")
			return 2
		}
		creds, err := agent.Enrol(cfg, t, *allowHTTP)
		if err != nil {
			fmt.Fprintln(stderr, err)
			return 1
		}
		fmt.Fprintf(stdout, "enrolled as %v (agent %v); start it: systemctl enable --now labdex-agent\n", creds["host"], creds["agent_id"])
		return 0
	case "health":
		ok, why := agent.Health(cfg.StateDir, time.Now())
		fmt.Fprintln(stdout, why)
		if ok {
			return 0
		}
		return 1
	case "sudoers":
		fmt.Fprint(stdout, runner.Sudoers(*user, cfg.Allow))
		return 0
	case "show":
		if sub.NArg() != 1 {
			fmt.Fprintln(stderr, "labdex-agent show: facts, discovery, patches or metrics")
			return 2
		}
		var out any
		switch sub.Arg(0) {
		case "facts":
			out = host.Facts()
		case "discovery":
			out = discovery.Collect(runner.New(), host.Proc)
		case "patches":
			out = patch.Collect(runner.New())
		case "metrics":
			out = host.NewMetrics(host.Proc).Collect()
		default:
			fmt.Fprintln(stderr, "labdex-agent show: facts, discovery, patches or metrics")
			return 2
		}
		enc := json.NewEncoder(stdout)
		enc.SetIndent("", "  ")
		_ = enc.Encode(out)
		return 0
	case "ssh-keys":
		return sshKeys(sub.Args(), cfg, stdin, stdout, stderr)
	case "pin-hub":
		return pinHub(cfg, stdout, stderr)
	case "run":
		creds := agent.LoadCredentials(cfg.StateDir)
		if creds == nil {
			fmt.Fprintf(stderr, "labdex-agent: not enrolled (no %s/credentials.json): run labdex-agent enrol\n", cfg.StateDir)
			return 2
		}
		a, err := agent.New(cfg, creds, runner.New(), func(m string) { fmt.Fprintln(stdout, m) })
		if err != nil {
			fmt.Fprintln(stderr, "labdex-agent:", err)
			return 1
		}
		sig := make(chan os.Signal, 1)
		signal.Notify(sig, syscall.SIGTERM, os.Interrupt)
		go func() { <-sig; a.Stop() }()
		var refused *agent.Refused
		if err := a.Run(); errors.As(err, &refused) {
			fmt.Fprintln(stderr, "labdex-agent:", err)
			return 3 // RestartPreventExitStatus=3 in the unit: a revoked agent stays stopped
		}
		return 0
	}
	top.Usage()
	return 2
}

// sshKeys is the root side of the ssh_keys jobs. The agent starts it through its sudo rules; the
// users and the capability come from agent.conf, never from the input.
func sshKeys(args []string, cfg *agent.Config, stdin io.Reader, stdout, stderr io.Writer) int {
	if len(args) != 1 || (args[0] != "report" && args[0] != "apply") {
		fmt.Fprintln(stderr, "labdex-agent ssh-keys: report or apply")
		return 2
	}
	if os.Geteuid() != 0 {
		fmt.Fprintln(stderr, "labdex-agent ssh-keys: run it as root (the agent does, through its sudo rules)")
		return 1
	}
	h := sshkeys.System()
	var out any
	if args[0] == "report" {
		out = h.Report(cfg.SSHUsers)
	} else {
		if !cfg.Allow["ssh_keys"] {
			fmt.Fprintln(stderr, "labdex-agent ssh-keys apply: agent.conf doesn't allow ssh_keys")
			return 1
		}
		// stdin is the hub's signed job, checked here against the key root pinned: the agent's
		// own user can pass it on, but can't make one up
		d, env, err := h.VerifyApply(stdin, time.Now())
		if err == nil {
			out, err = h.Apply(d, cfg.SSHUsers)
		}
		if err == nil {
			err = h.Applied(env)
		}
		if err != nil {
			fmt.Fprintln(stderr, "labdex-agent ssh-keys apply:", err)
			return 1
		}
	}
	_ = json.NewEncoder(stdout).Encode(out)
	return 0
}

// pinHub copies the hub's job-signing key and the agent id from the enrolment into a root-owned
// file, for the root side of ssh-keys apply. install.sh runs it right after enrol, as root; run it
// by hand only while you trust the agent's state folder (it's the agent user's to write).
func pinHub(cfg *agent.Config, stdout, stderr io.Writer) int {
	if os.Geteuid() != 0 {
		fmt.Fprintln(stderr, "labdex-agent pin-hub: run it as root")
		return 1
	}
	creds := agent.LoadCredentials(cfg.StateDir)
	if creds == nil {
		fmt.Fprintf(stderr, "labdex-agent pin-hub: not enrolled (no %s/credentials.json)\n", cfg.StateDir)
		return 2
	}
	if err := sshkeys.System().WritePin(sshkeys.Pin{AgentID: creds.AgentID, SigningKey: creds.SigningKey}); err != nil {
		fmt.Fprintln(stderr, "labdex-agent pin-hub:", err)
		return 1
	}
	fmt.Fprintf(stdout, "pinned agent %s and the hub's job-signing key in %s\n", creds.AgentID, sshkeys.PinFile)
	return 0
}
