# Agent Manager — תוכנית פיתוח

אתר שרץ על שרת ומאפשר ליצור, לנהל ולמחוק סוכני **PicoClaw**, כשכל סוכן רץ בקונטיינר Docker נפרד.

---

## 1. רקע: PicoClaw בקצרה

- עוזר AI קל משקל של Sipeed, כתוב ב-Go, בינארי יחיד (~10–20MB RAM, עולה בפחות משנייה).
- אימג' רשמי: `docker.io/sipeed/picoclaw:latest` (יש גם `:launcher` עם WebUI על פורט 18800).
- כל המצב של הסוכן נמצא ב-`/root/.picoclaw` בתוך הקונטיינר:
  - `config.json` – מודלים (`model_list`), ערוצים (`channel_list`: Telegram, Discord, Slack...), הגדרות `gateway`.
  - `.security.yml` – מפתחות API (בגרסאות החדשות).
  - `workspace/` – זיכרון, קבצים, skills.
- מצב הרצה לשרת: `picoclaw gateway` – מאזין ב-`gateway.port` (ברירת מחדל 18790), וצריך `PICOCLAW_GATEWAY_HOST=0.0.0.0` כדי שיהיה נגיש מחוץ לקונטיינר.
- אין endpoint רשמי של health → נשתמש בסטטוס הקונטיינר + בדיקת TCP לפורט.
- הפרויקט עדיין לפני v1.0 – פורמט הקונפיג משתנה (יש `picoclaw migrate`), לכן נקבע גרסת אימג' (tag) ולא `latest`.

**מסקנה:** "סוכן" אצלנו = קונטיינר `picoclaw gateway` + volume ייעודי עם `config.json` שאנחנו מייצרים.

---

## 2. ארכיטקטורה

```
 דפדפן ──HTTPS──► Caddy (reverse proxy, TLS)
                     │
                     ├──► Frontend (React, קבצים סטטיים)
                     └──► Backend API (FastAPI)
                              │  SQLite (משתמשים, סוכנים, אירועים)
                              │
                              └──► docker-socket-proxy ──► Docker Engine
                                                             │
                                  ┌──────────────┬───────────┴───┐
                                  ▼              ▼               ▼
                             agent-<id1>    agent-<id2>  ...  (sipeed/picoclaw:<tag>)
                             vol: agent-<id1>-data
```

### בחירת טכנולוגיות (המלצה)
| רכיב | בחירה | למה |
|---|---|---|
| Backend | Python 3.12 + FastAPI + `docker` SDK | פשוט, async, SDK רשמי ובשל ל-Docker |
| DB | SQLite (SQLAlchemy + Alembic) | מספיק לשרת יחיד, אפשר לעבור ל-Postgres בהמשך |
| Frontend | React + Vite + TypeScript + Tailwind | מהיר לפיתוח |
| לוגים בזמן אמת | WebSocket / SSE מה-backend | הזרמת `docker logs -f` לדפדפן |
| Reverse proxy | Caddy | TLS אוטומטי |
| גישה ל-Docker | `tecnativa/docker-socket-proxy` | לא לחשוף את `docker.sock` ישירות ל-backend |
| פריסה | docker-compose אחד לכל המערכת | |

---

## 3. מודל נתונים

**users**: `id, email, password_hash, role (admin/user), created_at`

**agents**:
`id (uuid), owner_id, name, status (creating/running/stopped/error/deleting), image_tag, container_id, volume_name, model_name, provider, channels (json), cpu_limit, mem_limit, created_at, updated_at`

**secrets**: `agent_id, key, value_encrypted` (מוצפן עם Fernet, מפתח מ-env של השרת)

**events** (audit): `id, agent_id, user_id, action, details, created_at`

---

## 4. מחזור חיים של סוכן

### יצירה (`POST /api/agents`)
1. ולידציה של הקלט (שם, ספק מודל, מפתח API, ערוצים + טוקנים, `allow_from`).
2. רשומה ב-DB עם `status=creating`.
3. יצירת volume: `agent-<id>-data`.
4. רינדור `config.json` (ו-`.security.yml`) מתבנית Jinja2 לפי הגרסה המקובעת של PicoClaw, וכתיבתם ל-volume (דרך קונטיינר עזר קצר או `put_archive`).
5. יצירת קונטיינר:
   - image: `sipeed/picoclaw:<pinned-tag>`
   - command: `picoclaw gateway`
   - env: `PICOCLAW_GATEWAY_HOST=0.0.0.0`, `PICOCLAW_LOG_LEVEL=info`
   - mount: `agent-<id>-data:/root/.picoclaw`
   - labels: `agent-manager=true`, `agent-manager.id=<id>`, `agent-manager.owner=<owner>`
   - limits: `mem_limit=128m`, `nano_cpus=0.5`, `pids_limit=256`
   - `restart_policy=unless-stopped`
   - רשת: `agents-net` ייעודית (יציאה לאינטרנט כן, גישה לרשת הפנימית של המערכת לא)
   - אבטחה: `cap_drop=ALL`, `no-new-privileges`, ללא `privileged`
6. הפעלה, המתנה לבדיקת בריאות (קונטיינר running + פורט 18790 פתוח) → `status=running`, אחרת `error` + שמירת לוגים אחרונים.

### פעולות נוספות
- `POST /api/agents/{id}/stop` / `start` / `restart`
- `PATCH /api/agents/{id}` – עדכון קונפיג → כתיבה מחדש ל-volume + restart
- `GET /api/agents/{id}/logs?tail=200` ו-`WS /api/agents/{id}/logs/stream`
- `GET /api/agents/{id}/stats` – CPU/RAM מ-`container.stats()`
- (אופציונלי) `POST /api/agents/{id}/message` – הרצת `picoclaw agent -m "..."` דרך `exec` לבדיקה מהירה מהאתר

### מחיקה (`DELETE /api/agents/{id}`)
1. `status=deleting`
2. stop (timeout 10s) → remove container
3. מחיקת volume (או אופציה "שמור נתונים" → גיבוי ל-tar לפני מחיקה)
4. מחיקת secrets, רשומת event, הסרה מה-DB

### Reconciliation
משימת רקע כל 30 שניות: משווה בין ה-DB לבין קונטיינרים עם label `agent-manager=true` – מעדכנת סטטוסים, מסמנת קונטיינרים יתומים, ומתקנת רשומות "תקועות" ב-creating/deleting.

---

## 5. ממשק משתמש

- **התחברות** (JWT ב-cookie httpOnly).
- **דשבורד**: טבלת סוכנים – שם, סטטוס (צבע), מודל, ערוצים, RAM/CPU, זמן ריצה, כפתורי Start/Stop/Restart/Delete.
- **אשף "סוכן חדש"**:
  1. שם + תיאור
  2. ספק מודל (OpenAI / Anthropic / DeepSeek / Ollama / OpenRouter...) + מודל + API key
  3. ערוצים (Telegram / Discord / Slack...) + טוקן + `allow_from`
  4. משאבים (RAM/CPU) ו-skills
  5. סיכום → יצירה, עם התקדמות חיה
- **דף סוכן**: פרטים, עריכת קונפיג (טופס + מצב JSON מתקדם), לוגים חיים, גרפי משאבים, היסטוריית אירועים.
- **מחיקה**: דיאלוג אישור שבו מקלידים את שם הסוכן.
- תמיכה ב-RTL/עברית.

---

## 6. אבטחה

- אין חשיפה של `docker.sock` ישירות – רק דרך socket-proxy עם הרשאות מינימליות (containers, volumes, networks, exec; בלי images build/swarm).
- ה-backend מטפל רק בקונטיינרים עם label `agent-manager=true` ובבעלות המשתמש המחובר.
- סודות מוצפנים ב-DB, לא נכתבים ללוגים, ומוצגים ממוסכים ב-UI.
- הקונטיינרים של הסוכנים: `cap_drop ALL`, `no-new-privileges`, מגבלות משאבים, `restrict_to_workspace: true`, רשת מבודדת.
- שקול לכבות את כלי ה-`exec` של PicoClaw כברירת מחדל (הוא מריץ פקודות shell בתוך הקונטיינר).
- הגבלת מספר סוכנים למשתמש (quota), rate limiting על ה-API.
- HTTPS בלבד, CSRF protection, סיסמאות ב-argon2.

---

## 7. מבנה הריפו

```
agent-manager/
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── api/            # routes: auth, agents, logs
│   │   ├── services/
│   │   │   ├── docker_service.py   # עטיפה ל-docker SDK
│   │   │   ├── agent_service.py    # לוגיקת מחזור חיים
│   │   │   └── config_renderer.py  # יצירת config.json
│   │   ├── templates/picoclaw/     # תבניות config לפי גרסה
│   │   ├── models/  db.py  security.py
│   │   └── workers/reconciler.py
│   ├── tests/
│   └── Dockerfile
├── frontend/
│   ├── src/ (pages, components, api client)
│   └── Dockerfile
├── deploy/
│   ├── docker-compose.yml   # caddy, backend, frontend, socket-proxy
│   └── Caddyfile
├── .env.example
└── README.md
```

---

## 8. שלבי עבודה (Milestones)

| # | שלב | תוצרים | הערכה |
|---|---|---|---|
| 0 | מחקר/POC | הרצה ידנית של `picoclaw gateway` בדוקר עם config מינימלי ובוט טלגרם; קיבוע גרסת אימג'; תיעוד פורמט הקונפיג | 1–2 ימים |
| 1 | שלד Backend | FastAPI, DB, migrations, `DockerService` (create/start/stop/remove/logs), טסטים | 2–3 ימים |
| 2 | מחזור חיים מלא | יצירה עם config renderer, מחיקה כולל volume, reconciler, health check | 2–3 ימים |
| 3 | אימות והרשאות | משתמשים, JWT, בעלות על סוכנים, הצפנת סודות | 1–2 ימים |
| 4 | Frontend | דשבורד, אשף יצירה, דף סוכן, מחיקה | 3–4 ימים |
| 5 | לוגים ומדדים | WebSocket logs, stats | 1–2 ימים |
| 6 | פריסה | docker-compose לפרודקשן, Caddy + TLS, socket-proxy, גיבויים | 1–2 ימים |
| 7 | הקשחה | quotas, rate limit, audit log, טסטי E2E (Playwright) | 2 ימים |

**MVP** = שלבים 0–2 + UI בסיסי (רשימה, יצירה, מחיקה) — בערך שבוע עבודה.

---

## 9. בדיקות

- Unit: config renderer (snapshot מול config.example.json של הגרסה המקובעת), ולידציות.
- Integration: מול Docker אמיתי (ב-CI עם Docker-in-Docker) – יצירה → running → מחיקה → אין שאריות (קונטיינר/volume).
- E2E: Playwright על הזרימה המלאה באתר.

---

## 10. סיכונים ושאלות פתוחות

- **שינויי פורמט ב-PicoClaw** (לפני v1.0) → קיבוע tag, תבניות לפי גרסה, ושימוש ב-`picoclaw migrate` בשדרוג.
- **Webhooks**: ערוצים מבוססי webhook (למשל LINE/WeCom) צריכים URL ציבורי לכל סוכן → ניתוב ב-Caddy לפי path/subdomain (`/hooks/<agent-id>` → קונטיינר:18790). Telegram/Discord עובדים ב-polling/WebSocket ולא צריכים את זה – כדאי להתחיל רק איתם.
- **WebUI של PicoClaw** (`:launcher`, פורט 18800) – האם לחשוף גם אותו לכל סוכן דרך proxy, או להסתפק בממשק שלנו?
- **שאלות להחלטה**:
  1. משתמש יחיד (אדמין) או רב-משתמשים?
  2. אילו ערוצים חובה ב-MVP (טלגרם בלבד?)
  3. מפתחות API – לכל סוכן בנפרד, או מפתח משותף ברמת השרת?
  4. כמה סוכנים צפויים במקביל ומה גודל השרת?
