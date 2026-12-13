# Detailed architecture

Full layered architecture and the user interaction loop of the current implementation. The README shows a short overview; this page is the detailed reference. Rules for approval, task states, recovery and corrections: [`state-and-safety.md`](state-and-safety.md). Original v1 design proposal: [`architecture.md`](architecture.md).

## Layered architecture

AccessPilot is a manager-style agent. It receives a user goal, obtains a structured plan from the LLM, validates that plan deterministically, requests approval for risky actions, executes only approved steps, independently verifies the external result, and recovers or escalates when the outcome is uncertain. User controls and status updates form a continuous loop through the accessible client.

```mermaid
flowchart TB
    classDef client fill:#E8F1FF,stroke:#2563EB,stroke-width:1.5px,color:#111827
    classDef gateway fill:#EDE9FE,stroke:#7C3AED,stroke-width:1.5px,color:#111827
    classDef planning fill:#ECFDF5,stroke:#059669,stroke-width:1.5px,color:#111827
    classDef safety fill:#FFF7ED,stroke:#EA580C,stroke-width:1.5px,color:#111827
    classDef execution fill:#FDF2F8,stroke:#DB2777,stroke-width:1.5px,color:#111827
    classDef recovery fill:#FEF2F2,stroke:#DC2626,stroke-width:1.5px,color:#111827
    classDef external fill:#F3F4F6,stroke:#4B5563,stroke-width:1.5px,color:#111827
    classDef state fill:#FEFCE8,stroke:#CA8A04,stroke-width:1.5px,color:#111827
    classDef infra fill:#F8FAFC,stroke:#64748B,stroke-width:1px,stroke-dasharray:4 3,color:#111827

    subgraph CLIENT["Accessible Client Layer"]
        VOICE["Voice input<br/>Microphone"]
        KEYBOARD["Keyboard input"]
        FALLBACK["Browser speech recognition<br/>separate fallback"]
        TRANSCRIPT["Transcript review/edit<br/>then Start task"]
        FEEDBACK["Status · plan · approval prompt<br/>verification result · escalation<br/>spoken and screen-reader output"]
        CONTROLS["User controls by voice or keyboard<br/>approve · pause · resume · stop · correct · status"]
    end

    subgraph PLATFORM["Gateway and Platform Layer"]
        SPEECH["Local Faster-Whisper<br/>POST /api/v1/speech/transcribe"]
        GATEWAY["FastAPI Gateway<br/>authentication · task isolation · task API"]
        ROUTER["Model Router<br/>local/cloud policy"]
        EVENTS["Redis Streams + /ws/session<br/>optional live step events"]
    end

    subgraph AGENT["AccessPilot Agent"]
        subgraph ORCHESTRATION["Planning and Orchestration"]
            PLANNER["Gemma 4 E4B planner<br/>proposes a structured plan only"]
            VALIDATOR["Deterministic plan validator<br/>allowlist · DAG · risk tiers · verify steps"]
            TASK["Task Manager<br/>state · plan versions · dispatch"]
            GATE["Safety / Approval Gate<br/>bound approval for every calendar write"]
        end
        subgraph EXECUTION["Execution and Verification"]
            EXECUTOR["Execution Router<br/>API → DOM → GUI"]
            JOURNAL["Write Journal<br/>idempotency keys"]
            VERIFIER["Independent Verifier<br/>read-back from external state"]
            RECOVERY["Recovery / Reconciliation<br/>re-read before any resend"]
        end
        subgraph STATES["Task state"]
            S_CREATED["CREATED"]
            S_AWAIT["AWAITING_APPROVAL"]
            S_EXEC["EXECUTING<br/>write, then verify step"]
            S_DONE["COMPLETED<br/>only after verified read-back"]
            S_ESC["ESCALATED<br/>user notified"]
        end
    end

    subgraph EXTERNAL["Controlled External Systems"]
        PORTAL["Student Portal<br/>controlled mock testbed"]
        MOCKCAL["Mock Calendar<br/>default"]
        GOOGLECAL["Google Calendar<br/>dedicated AccessPilot Test calendar, opt-in"]
    end

    DATABASE["PostgreSQL<br/>optional durable task state"]

    %% speech and task entry
    VOICE -->|"audio, after Stop"| SPEECH
    SPEECH -->|"text to edit"| TRANSCRIPT
    VOICE -.->|"optional"| FALLBACK
    FALLBACK -.->|"text to edit"| TRANSCRIPT
    KEYBOARD --> TRANSCRIPT
    TRANSCRIPT -->|"Start task: POST /api/v1/tasks"| GATEWAY
    CONTROLS -->|"control requests"| GATEWAY

    %% planning: the LLM only proposes
    GATEWAY --> TASK
    TASK -->|"instruction"| ROUTER
    ROUTER -->|"MODEL_MODE=live"| PLANNER
    PLANNER -->|"proposed plan"| VALIDATOR
    VALIDATOR -->|"validated plan"| TASK

    %% authorization and execution
    TASK --> GATE
    GATE -->|"dispatch only when AUTO_DISPATCH=1 and approval is valid"| EXECUTOR
    EXECUTOR --> JOURNAL
    EXECUTOR <-->|"read deadline"| PORTAL
    EXECUTOR -->|"approved write"| MOCKCAL
    EXECUTOR -.->|"approved write, opt-in"| GOOGLECAL

    %% independent verification and recovery
    EXECUTOR -->|"ids to look up, not proof"| VERIFIER
    MOCKCAL -->|"independent read"| VERIFIER
    GOOGLECAL -.->|"independent read"| VERIFIER
    VERIFIER -->|"verified"| S_DONE
    VERIFIER -->|"uncertain"| RECOVERY
    RECOVERY -->|"re-read external state"| VERIFIER
    RECOVERY -.->|"only if read-back proves absent:<br/>one resend, same idempotency key"| EXECUTOR
    RECOVERY -->|"cannot confirm"| S_ESC

    %% task state
    TASK -.->|"owns"| S_CREATED
    S_CREATED --> S_AWAIT
    S_AWAIT -->|"valid approval"| S_EXEC
    S_EXEC --> S_DONE
    S_EXEC --> S_ESC

    %% feedback loop and optional infrastructure
    TASK -.-> DATABASE
    EXECUTOR -.->|"step events"| EVENTS
    GATEWAY -.->|"task status by polling"| FEEDBACK
    EVENTS -.->|"live updates"| FEEDBACK
    FEEDBACK -.->|"user decides"| CONTROLS

    class VOICE,KEYBOARD,FALLBACK,TRANSCRIPT,FEEDBACK,CONTROLS client
    class GATEWAY,SPEECH,ROUTER gateway
    class PLANNER,VALIDATOR,TASK planning
    class GATE safety
    class EXECUTOR,JOURNAL,VERIFIER execution
    class RECOVERY recovery
    class PORTAL,MOCKCAL,GOOGLECAL external
    class S_CREATED,S_AWAIT,S_EXEC,S_DONE,S_ESC state
    class EVENTS,DATABASE infra
    style AGENT fill:#F8FAFC,stroke:#0F172A,stroke-width:3px,color:#0F172A
```

**Diagram notes**

- The thick box is the **AccessPilot Agent**: planner, validator, task manager, safety gate, execution router, write journal, verifier, and recovery. The LLM sits inside it but only proposes a plan; it never calls a calendar.
- Solid arrows are synchronous control or data flow. Dashed arrows are optional infrastructure, opt-in paths, or asynchronous status and event flow.
- The safety gate does not authorize writes on its own: a calendar write runs only after a valid approval bound to the user, step, plan version, arguments and expiry, and only when `AUTO_DISPATCH=1`. Read-only steps need no approval.
- Recovery never retries a write blindly. It reads the external system again; it resends once, with the same idempotency key, only when that read proves nothing was written. If the outcome still cannot be confirmed, the task is `ESCALATED` and the user is told.
- Verification runs as a separate verify step while the task is `EXECUTING`. The schema also defines `VERIFYING` and `READY`; the current backend does not stop in `VERIFYING`, and shows `READY` only briefly after approval. Pause, stop and correction move a task to `PAUSED` or `CANCELLED`.
- The student portal is a controlled mock testbed. The mock calendar is the default; Google Calendar is used only with `ACCESSPILOT_LIVE_GOOGLE=1`. With `MODEL_MODE=mock`, a deterministic planner replaces Gemma 4 and the same validation applies.
- PostgreSQL and Redis are optional. Without Redis, the client gets all status by polling.

## User interaction and feedback loop

```mermaid
sequenceDiagram
    autonumber
    actor User as User (voice or keyboard)
    participant Client as Accessible client
    participant Gateway as Gateway
    participant Agent as AccessPilot Agent

    User->>Client: Speak or type the goal
    Client->>Gateway: Audio to local Faster-Whisper
    Gateway-->>Client: Transcript to review and edit
    User->>Client: Start task
    Client->>Gateway: POST /api/v1/tasks
    Gateway->>Agent: Plan, validate, dispatch read-only steps
    loop Until COMPLETED, ESCALATED, failed or stopped
        Client->>Gateway: GET /api/v1/tasks/{id} (optional live events via /ws/session)
        Gateway-->>Client: Status, plan, approval prompt, verification result or escalation
        Client-->>User: Spoken and screen-reader announcement
        alt Approve or reject
            User->>Client: Approve or reject the calendar write
            Client->>Gateway: POST /api/v1/tasks/{id}/confirmations/{step_id}
            Gateway->>Agent: Record bound approval, then dispatch
        else Pause, resume, stop or correct
            User->>Client: Control by voice or keyboard
            Client->>Gateway: POST /api/v1/tasks/{id}/interrupt
            Gateway->>Agent: Update task state
        else What happened?
            User->>Client: Status request
            Client->>Gateway: GET /api/v1/tasks/{id}/summary
            Gateway-->>Client: Summary built from the task record
        end
    end
```
