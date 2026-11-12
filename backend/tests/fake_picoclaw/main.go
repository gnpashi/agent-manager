// Fake PicoClaw image used only by integration tests. It mimics the parts of
// the real image the manager relies on: `picoclaw onboard`, the entrypoint
// that runs `picoclaw gateway` once config.json exists, the /health endpoint
// on 18790, and `wget` for the container health check. The gateway refuses
// to start unless config.json has the fields the manager is expected to write.
package main

import (
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"time"
)

var home = filepath.Join(os.Getenv("HOME"), ".picoclaw")

func main() {
	name := filepath.Base(os.Args[0])
	args := os.Args[1:]
	if name == "wget" {
		os.Exit(wget(args))
	}
	if name == "rm" { // supports `rm -rf PATH...`
		for _, a := range args {
			if a != "-rf" && a != "-r" && a != "-f" {
				must(os.RemoveAll(a))
			}
		}
		return
	}
	if len(args) == 0 {
		fmt.Println("usage: picoclaw onboard|gateway|entrypoint")
		os.Exit(2)
	}
	switch args[0] {
	case "onboard":
		onboard()
	case "entrypoint":
		_, errW := os.Stat(filepath.Join(home, "workspace"))
		_, errC := os.Stat(filepath.Join(home, "config.json"))
		if os.IsNotExist(errW) && os.IsNotExist(errC) {
			onboard()
			fmt.Println("First-run setup complete.")
			return
		}
		gateway()
	case "gateway":
		gateway()
	case "quiet":
		// Logs once and then stays silent, like an idle PicoClaw gateway.
		fmt.Println("quiet: started")
		for {
			time.Sleep(time.Hour)
		}
	default:
		fmt.Println("unknown command", args[0])
		os.Exit(2)
	}
}

func onboard() {
	must(os.MkdirAll(filepath.Join(home, "workspace", "memory"), 0o755))
	must(os.WriteFile(filepath.Join(home, "workspace", "AGENTS.md"), []byte("# fake\n"), 0o644))
	must(os.WriteFile(filepath.Join(home, "config.json"), []byte(`{"version":3}`), 0o600))
	must(os.WriteFile(filepath.Join(home, ".security.yml"), []byte("model_list: {}\n"), 0o600))
	fmt.Println("onboard: created", home)
}

func gateway() {
	data, err := os.ReadFile(filepath.Join(home, "config.json"))
	must(err)
	var cfg struct {
		Version   int `json:"version"`
		ModelList []struct {
			Model   string   `json:"model"`
			APIKeys []string `json:"api_keys"`
		} `json:"model_list"`
		ChannelList map[string]struct {
			Enabled   bool     `json:"enabled"`
			AllowFrom []string `json:"allow_from"`
			Settings  struct {
				Token string `json:"token"`
			} `json:"settings"`
		} `json:"channel_list"`
		Gateway struct {
			Host string `json:"host"`
			Port int    `json:"port"`
		} `json:"gateway"`
	}
	must(json.Unmarshal(data, &cfg))
	tg := cfg.ChannelList["telegram"]
	if cfg.Version != 3 || len(cfg.ModelList) == 0 || !tg.Enabled || tg.Settings.Token == "" || len(tg.AllowFrom) == 0 {
		fmt.Println("FATAL invalid config:", string(data))
		os.Exit(1)
	}
	fmt.Printf("gateway starting model=%s telegram_allow_from=%v\n", cfg.ModelList[0].Model, tg.AllowFrom)
	http.HandleFunc("/health", func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprintln(w, `{"status":"ok"}`)
	})
	go func() {
		for range time.Tick(5 * time.Second) {
			fmt.Println("heartbeat", time.Now().UTC().Format(time.RFC3339))
		}
	}()
	must(http.ListenAndServe(fmt.Sprintf("0.0.0.0:%d", cfg.Gateway.Port), nil))
}

func wget(args []string) int {
	url := args[len(args)-1]
	c := http.Client{Timeout: 3 * time.Second}
	r, err := c.Get(url)
	if err != nil || r.StatusCode != 200 {
		return 1
	}
	return 0
}

func must(err error) {
	if err != nil {
		fmt.Println("FATAL", err)
		os.Exit(1)
	}
}
