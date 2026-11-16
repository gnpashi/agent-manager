// Fake PicoClaw image used only by integration tests. It mimics the parts of
// the real image the manager relies on: `picoclaw onboard`, the entrypoint
// that runs `picoclaw gateway` once config.json exists, the /health endpoint
// on 18790, and `wget` for the container health check. The gateway refuses
// to start unless config.json has the fields the manager is expected to write.
package main

import (
	"bufio"
	"crypto/sha1"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"io"
	"net"
	"strings"
	"fmt"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"time"
)

// Open pico connections per session: like the real gateway, a scheduled
// message reaches a session only through its open connections.
var (
	connsMu  sync.Mutex
	sessions = map[string]map[net.Conn]bool{}
	writeMu  sync.Mutex
)

func broadcast(session, typ string, payload map[string]any) bool {
	connsMu.Lock()
	defer connsMu.Unlock()
	for c := range sessions[session] {
		picoSend(c, typ, payload)
	}
	return len(sessions[session]) > 0
}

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
	tg, hasTG := cfg.ChannelList["telegram"]
	pico, hasPico := cfg.ChannelList["pico"]
	tgOK := hasTG && tg.Enabled && tg.Settings.Token != "" && len(tg.AllowFrom) > 0
	picoOK := hasPico && pico.Enabled && pico.Settings.Token != ""
	if cfg.Version != 3 || len(cfg.ModelList) == 0 || (hasTG && !tgOK) || (!tgOK && !picoOK) {
		fmt.Println("FATAL invalid config:", string(data))
		os.Exit(1)
	}
	fmt.Printf("gateway starting model=%s telegram=%v telegram_allow_from=%v pico=%v\n",
		cfg.ModelList[0].Model, tgOK, tg.AllowFrom, picoOK)
	http.HandleFunc("/health", func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprintln(w, `{"status":"ok"}`)
	})
	if picoOK {
		servePico(pico.Settings.Token)
	}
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

// ---- minimal pico channel (WebSocket, stdlib only) ----

func servePico(token string) {
	authed := func(r *http.Request) bool { return r.Header.Get("Authorization") == "Bearer "+token }
	http.HandleFunc("/pico/media/", func(w http.ResponseWriter, r *http.Request) {
		if !authed(r) {
			http.Error(w, "unauthorized", 401)
			return
		}
		fmt.Fprint(w, "hello from the agent\n")
	})
	http.HandleFunc("/pico/ws", func(w http.ResponseWriter, r *http.Request) {
		if !authed(r) {
			http.Error(w, "unauthorized", 401)
			return
		}
		hj, _ := w.(http.Hijacker)
		conn, rw, err := hj.Hijack()
		if err != nil {
			return
		}
		h := sha1.Sum([]byte(r.Header.Get("Sec-WebSocket-Key") + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"))
		fmt.Fprintf(rw, "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n",
			base64.StdEncoding.EncodeToString(h[:]))
		rw.Flush()
		session := r.URL.Query().Get("session_id")
		fmt.Println("pico client connected session", session)
		connsMu.Lock()
		if sessions[session] == nil {
			sessions[session] = map[net.Conn]bool{}
		}
		sessions[session][conn] = true
		connsMu.Unlock()
		go func() {
			picoLoop(conn, rw.Reader, session)
			connsMu.Lock()
			delete(sessions[session], conn)
			connsMu.Unlock()
		}()
	})
}

func wsRead(r *bufio.Reader) (byte, []byte, error) {
	var hdr [2]byte
	if _, err := io.ReadFull(r, hdr[:]); err != nil {
		return 0, nil, err
	}
	op := hdr[0] & 0x0f
	n := uint64(hdr[1] & 0x7f)
	if n == 126 {
		var b [2]byte
		io.ReadFull(r, b[:])
		n = uint64(binary.BigEndian.Uint16(b[:]))
	} else if n == 127 {
		var b [8]byte
		io.ReadFull(r, b[:])
		n = binary.BigEndian.Uint64(b[:])
	}
	var mask [4]byte
	if hdr[1]&0x80 != 0 {
		io.ReadFull(r, mask[:])
	}
	buf := make([]byte, n)
	if _, err := io.ReadFull(r, buf); err != nil {
		return 0, nil, err
	}
	if hdr[1]&0x80 != 0 {
		for i := range buf {
			buf[i] ^= mask[i%4]
		}
	}
	return op, buf, nil
}

func wsWrite(c net.Conn, op byte, data []byte) {
	h := []byte{0x80 | op}
	switch {
	case len(data) < 126:
		h = append(h, byte(len(data)))
	case len(data) < 65536:
		h = append(h, 126, byte(len(data)>>8), byte(len(data)))
	default:
		h = append(h, 127)
		var b [8]byte
		binary.BigEndian.PutUint64(b[:], uint64(len(data)))
		h = append(h, b[:]...)
	}
	c.Write(append(h, data...))
}

func picoSend(c net.Conn, typ string, payload map[string]any) {
	b, _ := json.Marshal(map[string]any{"type": typ, "timestamp": time.Now().UnixMilli(), "payload": payload})
	writeMu.Lock()
	defer writeMu.Unlock()
	wsWrite(c, 1, b)
}

func picoLoop(c net.Conn, r *bufio.Reader, session string) {
	defer c.Close()
	n := 0
	var active chan struct{} // the "think" task in progress, closed by /stop
	for {
		op, data, err := wsRead(r)
		if err != nil || op == 8 {
			return
		}
		if op == 9 {
			wsWrite(c, 10, data)
			continue
		}
		if op != 1 {
			continue
		}
		var msg struct {
			Type    string         `json:"type"`
			Payload map[string]any `json:"payload"`
		}
		if json.Unmarshal(data, &msg) != nil || msg.Type != "message.send" {
			continue
		}
		content, _ := msg.Payload["content"].(string)
		media, _ := msg.Payload["media"].([]any)
		n++
		id := fmt.Sprintf("reply-%d-%d", time.Now().UnixNano(), n)
		if strings.TrimSpace(content) == "/stop" { // PicoClaw's built-in command
			text := "No active task to stop."
			if active != nil {
				close(active)
				active = nil
				text = "Task stopped. \"think slowly\" was canceled."
			}
			picoSend(c, "message.create", map[string]any{"message_id": id, "content": text})
			picoSend(c, "typing.stop", nil)
			continue
		}
		picoSend(c, "typing.start", nil)
		if strings.Contains(content, "think slowly") {
			// A long task that only ends when stopped (or after a minute).
			stop := make(chan struct{})
			active = stop
			go func() {
				picoSend(c, "message.create", map[string]any{"message_id": id + "-th", "content": "Working on it", "kind": "thought"})
				select {
				case <-stop:
				case <-time.After(time.Minute):
					picoSend(c, "message.create", map[string]any{"message_id": id, "content": "Finished slowly."})
					picoSend(c, "typing.stop", nil)
				}
			}()
			continue
		}
		if strings.Contains(content, "remind me later") {
			job := map[string]any{"version": 1, "jobs": []map[string]any{
				{"id": "later1", "name": "Call mom", "enabled": true,
					"schedule": map[string]any{"kind": "cron", "expr": "0 9 * * *"},
					"state":    map[string]any{"nextRunAtMs": time.Now().Add(time.Hour).UnixMilli()},
					"payload":  map[string]any{"kind": "agent_turn", "message": "Remind the user to call mom", "channel": "pico", "to": "pico:" + session}},
				{"id": "other1", "name": "Someone else's", "enabled": true,
					"schedule": map[string]any{"kind": "at", "atMs": time.Now().Add(2 * time.Hour).UnixMilli()},
					"payload":  map[string]any{"kind": "agent_turn", "message": "x", "channel": "pico", "to": "pico:web-other"}},
			}}
			b, _ := json.Marshal(job)
			must(os.MkdirAll(filepath.Join(home, "workspace", "cron"), 0o755))
			must(os.WriteFile(filepath.Join(home, "workspace", "cron", "jobs.json"), b, 0o644))
			picoSend(c, "message.create", map[string]any{"message_id": id, "content": "Every day at 9 I'll remind you to call mom."})
			picoSend(c, "typing.stop", nil)
			continue
		}
		if strings.Contains(content, "remind me") {
			// Like PicoClaw's cron tool: the job is stored in workspace/cron/jobs.json
			// and fires later into this session (lost if nobody is connected then).
			job := map[string]any{"version": 1, "jobs": []map[string]any{{
				"id": "job1", "name": "reminder", "enabled": true, "deleteAfterRun": true,
				"schedule": map[string]any{"kind": "at", "atMs": time.Now().Add(6 * time.Second).UnixMilli()},
				"payload":  map[string]any{"kind": "agent_turn", "message": "remind", "channel": "pico", "to": "pico:" + session},
			}}}
			b, _ := json.Marshal(job)
			must(os.MkdirAll(filepath.Join(home, "workspace", "cron"), 0o755))
			must(os.WriteFile(filepath.Join(home, "workspace", "cron", "jobs.json"), b, 0o644))
			picoSend(c, "message.create", map[string]any{"message_id": id, "content": "OK, I'll remind you."})
			picoSend(c, "typing.stop", nil)
			go func() {
				time.Sleep(6 * time.Second)
				delivered := broadcast(session, "message.create", map[string]any{"message_id": id + "-cron", "content": "⏰ Reminder: drink water"})
				fmt.Println("cron fired for session", session, "delivered:", delivered)
				os.Remove(filepath.Join(home, "workspace", "cron", "jobs.json"))
			}()
			continue
		}
		if strings.Contains(content, "think") {
			// A turn like the real gateway's: placeholder, reasoning, a tool call,
			// a gap in the typing signal, then the placeholder becomes the answer.
			ph := id + "-ph"
			picoSend(c, "message.create", map[string]any{"message_id": ph, "content": "Thinking... 💭", "placeholder": true})
			time.Sleep(300 * time.Millisecond)
			picoSend(c, "message.create", map[string]any{"message_id": id + "-th", "content": "The user wants", "kind": "thought", "thought": true})
			time.Sleep(300 * time.Millisecond)
			picoSend(c, "message.update", map[string]any{"message_id": id + "-th", "content": "The user wants me to look at the site first.", "kind": "thought", "thought": true})
			picoSend(c, "message.create", map[string]any{"message_id": id + "-tc", "content": "", "kind": "tool_calls",
				"tool_calls": []map[string]any{{"id": "call_1", "type": "function", "function": map[string]any{"name": "read_file", "arguments": `{"path": "site/index.html"}`}}}})
			picoSend(c, "typing.stop", nil)
			time.Sleep(1200 * time.Millisecond)
			picoSend(c, "typing.start", nil)
			time.Sleep(600 * time.Millisecond)
			picoSend(c, "message.update", map[string]any{"message_id": ph, "content": "Done thinking: **all good**."})
			picoSend(c, "typing.stop", nil)
			continue
		}
		reply := "echo: " + strings.SplitN(content, "\n", 2)[0]
		if strings.Contains(content, "code please") {
			reply = "Here you go:\n\n```python\nprint('hi')\n```"
		}
		if len(media) > 0 {
			reply += fmt.Sprintf(" | got %d image(s)", len(media))
		}
		// Prove uploaded files are really in the workspace.
		for _, line := range strings.Split(content, "\n") {
			if i := strings.Index(line, "uploads/"); i >= 0 {
				p := strings.Fields(line[i:])[0]
				if b, err := os.ReadFile(filepath.Join(home, "workspace", p)); err == nil {
					reply += fmt.Sprintf(" | read %s: %q", p, strings.SplitN(string(b), "\n", 2)[0])
				}
			}
		}
		// Stream: create, then update with the full text.
		picoSend(c, "message.create", map[string]any{"message_id": id, "content": "…"})
		time.Sleep(150 * time.Millisecond)
		picoSend(c, "message.update", map[string]any{"message_id": id, "content": reply})
		if strings.Contains(content, "send me a file") {
			picoSend(c, "message.create", map[string]any{
				"message_id": id + "-file", "content": "Here is your file",
				"attachments": []map[string]any{{"type": "file", "url": "/pico/media/ref-1", "filename": "report.txt", "content_type": "text/plain"}},
			})
		}
		picoSend(c, "typing.stop", nil)
	}
}
