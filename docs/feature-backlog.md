# Feature backlog by component

| Feature group | Priority | Component | Acceptance outcome |
|---|---|---|---|
| Text+voice, accessible input/status | P0 | Accessible Client Layer (UI), Planning and Orchestration Layer (ASR) | transcribed/typed task matches intent; no-mouse navigation |
| Intent, structured DAG planning | P0 | Planning and Orchestration Layer | valid plan/action allowlist, no dependency cycles |
| Durable task state, audit journal | P0 | Planning and Orchestration Layer (+ Gateway and Platform Layer DB infrastructure) | survives restart; plan versions maintained |
| Gateway, auth, service/event infrastructure | P0 | Gateway and Platform Layer | accessible APIs, contracts, authenticated event channel |
| Portal DOM + Calendar API | P0 | Execution and Verification Layer | read and write on controlled mock/test systems |
| Verification and uncertain-write policy | P0 | Execution and Verification Layer | no false done or blind duplicate write |
| Pause/resume and approval | P0 | Planning and Orchestration Layer, Execution and Verification Layer and Accessible Client Layer, each through its interface | paused dispatch; scoped authorization |
| Spoken mid-task correction and selective replan | P1 | Planning and Orchestration Layer + Accessible Client Layer | preserve unrelated verified steps |
| API→DOM fallback + compensation | P1 | Execution and Verification Layer | no duplicate writes under S4 and S7 |
| Local/cloud model routing | P1 | Gateway and Platform Layer | empirical quality/cost/latency trade-off |
| Visual GUI real model | P2 | Execution and Verification Layer | grounded supported-page benchmark |
| Full duplex and mobile app | P2 | Planning and Orchestration Layer / Accessible Client Layer | separately evaluated after MVP |
| Kubernetes/production observability | P2 | Gateway and Platform Layer | only after measurable need |

Definitions: P0 means minimal integrated demo; P1 research differentiators; P2 stretch. This is the **proposed** split by component, not evidence of work already completed.
