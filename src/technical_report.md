# Industrial-Grade Datasheet Specification Extraction Pipeline Technical Report
**[English Version](technical_report.md) | [中文版本](technical_report_zh.md)**

## Industrial-Grade Datasheet Specification Extraction Pipeline Technical Report

---

## 1. Executive Summary
This report presents the core system architecture, microservices communication protocol, agentic workflows, and engineering considerations of the **Industrial-Grade Datasheet Specification Extraction Pipeline**.

The system is designed to parse complex electrical parameter tables and mechanical schematic drawings from electronic component datasheets (PDF format). It implements a **microservices-based Model Context Protocol (MCP) and LangGraph StateGraph-orchestrated Dual-Agent Self-Correction** extraction pipeline. The entire codebase is modularized, managed through FastAPI's asynchronous lifespan hooks, and mounted with an elegant Gradio-based interactive spec dashboard.

To guarantee true **Generalization Capability**, the system completely avoids hardcoded "upper/lower bound" dimension checks or chip-specific overrides. Instead, it introduces **Adaptive Relative Geometric Calibration**. Leveraging multi-modal vision and geometric invariants, the system aligns packages with lead axes and SMT terminal shapes, achieving high-precision extraction across any standard leaded or leadless package.

---

## 2. System Pipeline Flowchart
The execution pipeline is divided into three key phases: "Microservices Lifecycle Management," "LangGraph Workflow Scheduling," and "Dual-Agent Closed-Loop Correction." Below is the complete Mermaid flowchart:

```mermaid
flowchart TD
    %% Node Style Definitions
    classDef startEnd fill:#1f6feb,stroke:#58a6ff,stroke-width:2px,color:#fff;
    classDef routing fill:#238636,stroke:#2ea043,stroke-width:1.5px,color:#fff;
    classDef process fill:#21262d,stroke:#30363d,stroke-width:1.5px,color:#c9d1d9;
    classDef decision fill:#9e6a00,stroke:#d29922,stroke-width:1.5px,color:#fff;
    classDef lockNode fill:#da3633,stroke:#f85149,stroke-width:1.5px,color:#fff;
    classDef cacheNode fill:#8957e5,stroke:#bc8cff,stroke-width:1.5px,color:#fff;

    %% Entrypoint & Web Routing Layer
    subgraph S0 [0. Entrypoint & FastAPI Lifespan Hooks]
        A([User Accesses System]) --> B{What is the Request Type?}
        B -->|1. Web Interface| C[FastAPI HTTP Middleware]
        C -->|Redirect to /ui/| E[Gradio UI Interactive Dashboard]
        
        B -->|2. Programmatic API| F[FastAPI /extract POST Endpoint]
        
        %% FastAPI Lifespan management
        G[FastAPI Lifespan Startup] -->|Initialize| H[MultiServerMCPClient]
        H -->|Spawn three FastMCP stdio subprocesses| I1[DocServer Subprocess]
        H -->|Spawn three FastMCP stdio subprocesses| I2[ExtractServer Subprocess]
        H -->|Spawn three FastMCP stdio subprocesses| I3[AuditServer Subprocess]
    end

    %% LangGraph Orchestration Workflow
    subgraph S1 [1. LangGraph StateGraph Workflow Engine]
        E -->|Batch Upload PDFs| K[Trigger run_extraction_agent]
        F -->|Post PDF File Arrays| K
        
        K --> L[Initialize AgentState Dictionary]
        L --> M[Node 1: parse_node]
        
        %% parse_node
        M -->|Call DocServer| N{Check Local Cache for md/meta?}
        N -->|Cache Hit| O1[Directly load pre-extracted data]
        N -->|Cache Miss| O2[Acquire thread lock _marker_lock<br/>Run heavy Marker OCR parser]
        O2 --> O3[Release thread lock]
        
        O1 --> P[PyMuPDF 2.2x High-res Smart Rendering<br/>Save images to disk to mitigate stdio deadlock]
        O3 --> P
        P --> Q[Transition to Node 2: extract_node]
        
        %% extract_node
        Q -->|Call ExtractServer| R[AzureChatOpenAI with_structured_output<br/>Extract ComponentData JSON]
        R --> S[Transition to Node 3: audit_node]
        
        %% audit_node
        S -->|Call AuditServer| T[AzureChatOpenAI with_structured_output QA Audit]
        T --> U[Execute local Python check py_sanity_check<br/>Verify SMT geometric axes and ratios]
        U --> V{Do both QA and local checks pass?}
        
        %% router Conditional Edges
        V -->|No & attempt < 3| W[Inject corrections & tactical hints<br/>into messages_history]
        W -->|Retry extraction| Q
        
        V -->|Yes OR attempt >= 3| X[Transition to END state<br/>Fallback to best_parsed_data on failure]
    end

    %% Post-Processing & Output
    subgraph S2 [2. Post-Processing & Rendering]
        X --> Y[Format and align VF and IR specs]
        Y --> Z[Output final JSON & sync Gradio UI Tables]
    end

    %% Apply styles
    class A,Z startEnd;
    class B,N,V decision;
    class C,E,F,G routing;
    class H,I1,I2,I3,L,M,O1,P,Q,R,S,T,U,W,Y process;
    class O2,O3 lockNode;
    class O1 cacheNode;
```

---

## 3. Codebase Repository Directory Structure
To achieve strict modularity and high maintainability, the codebase decouples core functionalities into dedicated files:

```
c:\Users\USER\Desktop\0508_datasheet\
├── src/                             # Core source directory
│   ├── __init__.py
│   ├── config.py                    # Credentials management: Azure OpenAI API keys and parameters
│   ├── models.py                    # Validation schemas: Pydantic V2 schemas and local physical checks (py_sanity_check)
│   ├── agent.py                     # Workflow engine: LangGraph StateGraph coordinator and tactical hints
│   ├── mcp_client.py                # MCP client: MultiServerMCPClient stdio thread-safe connection manager
│   ├── mcp_server.py                # MCP servers: Houses DocServer, ExtractServer, and AuditServer tools
│   ├── ui.py                        # Web UI: Gradio Blocks spec auditing tables and comparison board
│   ├── main.py                      # Server entrypoint: FastAPI app hosting Gradio UI with Lifespan hooks
│   ├── requirements.txt             # Environment dependencies list
│   ├── technical_report.md          # Technical report for the auto-extraction pipeline (English, this file)
│   └── technical_report_zh.md       # Technical report (Traditional Chinese)
│
├── dataset/                         # Raw test datasheet PDF directory
├── marker_results/                  # Pre-extracted OCR caches (.md and TOC _meta.json)
├── validate_ultra.py                # Strict automated physical tolerances validation script
├── readme_zh.md                     # Documentation (Traditional Chinese)
└── readme.md                        # Primary documentation (English)
```

---

## 4. Modular System Implementation

### 4.1 `src/mcp_client.py` & `src/mcp_server.py`: Microservices Architecture & Windows Threading Optimization
The system separates heavy parsing ("doc"), extraction ("extract"), and audits ("audit") into decoupled MCP subprocesses.
*   **Stdio Subprocess Lifecycle Management**:
    `MultiServerMCPClient` uses `StdioServerParameters` to spawn three `FastMCP` subprocesses dynamically on startup using the active interpreter (`sys.executable`):
    ```python
    params = StdioServerParameters(
        command=sys.executable,
        args=[MCP_SERVER_SCRIPT, server_type],
        env=env,
    )
    ```
    Force-injects `PYTHONIOENCODING=utf-8` to eliminate CP950 terminal decoding exceptions and crashes.
*   **Disk Image Caching to Prevent Stdio Pipe Deadlock**:
    Traditional MCP pipelines that transmit massive Base64 image payloads over stdio std_pipes quickly trigger deadlocks on Windows due to small pipe buffer sizes. The system optimizes this by utilizing **Disk Caching**: `render_pages` writes high-res JPEGs to a temporary directory and passes only "absolute path lists," drastically lowering the Stdio I/O burden.

### 4.2 `src/agent.py`: Agentic Workflow based on LangGraph StateGraph
The coordinator file `src/agent.py` orchestrates the extraction flow using a LangGraph `StateGraph`:
1.  **Global State Dictionary (`AgentState`)**: Maintains the execution lifecycle, tracking raw markdowns, image paths, structured output JSONs, dialog history (`messages_history`), QA feedback, and retry counters.
2.  **State Nodes & Transitions**:
    *   `parse_node` $\rightarrow$ Commands `DocServer` to extract text and localize pages.
    *   `extract_node` $\rightarrow$ Directs `ExtractServer` to generate structured specs.
    *   `audit_node` $\rightarrow$ Leverages `AuditServer` and local checks to audit the output.
3.  **Conditional Edge Routing**:
    ```python
    def router(state: AgentState) -> str:
        if state.get("audit_passed", False) or attempt >= MAX_CORRECTION_ATTEMPTS:
            return END
        return "extract_node"
    ```
4.  **Best-Guess Fallback**: If the loop exhausts all 3 retries without passing the QA audit, the pipeline automatically falls back to the "best-guess" output (the iteration with the fewest warnings), ensuring uninterrupted enterprise reliability.

### 4.3 `src/models.py`: Pydantic Constraints & Adaptive Local Validation Layer
To preserve generalizability, the system completely avoids hardcoding static dimensional boundaries or chip-specific overrides.
`py_sanity_check` relies strictly on **relative geometric invariants and aspect ratios**:
*   **Universal Thickness Invariant**: Component Height represents vertical thickness perpendicular to the PCB, which must strictly be the smallest dimension (`Height < Length` and `Height < Width`).
*   **SMT Axis Alignment Check**:
    For multi-pin packages like SOT-23, the plastic body length (`Length`, symbol D max) must physically be larger than or equal to the total outer lead span width (`Width`, symbol HE max). If `Length < Width`, the system flags an "axis swap" and prompts the LLM to swap the dimensions.
*   **Carrier Pocket Exclusion**:
    For SOD packages, to verify that component thickness was not mistakenly extracted from the packaging carrier tape pocket (which is much deeper than the device itself), the system evaluates the aspect ratio. If Height >= Width * 0.85, the value is flagged as pocket depth Ko, prompting the LLM to re-evaluate package outline drawings.

### 4.4 `src/main.py` & `src/ui.py`: FastAPI Lifespan & Gradio Three-Table Dashboard
*   **FastAPI Lifespan Hooks** manage the global connection client asynchronously:
    ```python
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await init_global_client()
        yield
        await close_global_client()
    ```
    This guarantees that all MCP stdio subprocesses spawn upon server startup and are cleanly terminated upon exit, leaving zero zombie processes.
*   **Gradio UI Dashboard (`ui.py`)**: Configures a high-performance web interface supporting batch PDF uploads. Once extracted, VF and IR arrays are formatted dynamically into `value @condition` strings and displayed across Temperature, Dimension, and Electrical parameters tables.

---

## 5. Zero-Hardcoding & Generalization Invariance
To ensure extraction accuracy without relying on hardcoded static limits, the system enforces geometric rules and contextual constraints in the prompts and auditors:

1.  **Zero Physical Hints**:
    Prompts inside `src/` are completely free of absolute dimensional numbers or part names. The LLM must rely entirely on visual spatial reasoning and mechanical symbol semantics to extract specifications.
2.  **Land Pattern Bounding**:
    Instructs the LLM to identify soldering land pattern drawings, utilizing the outer footprint span as a self-bounding geometric limit to prevent lead-span measurements from exceeding land boundaries.
3.  **Lead-Body Disambiguation (JEDEC vs. JEITA Standard Resolution)**:
    Directs the LLM to resolve symbol nomenclature conflicts in multi-pin packages like SOT-23:
    *   **JEITA Standard (e.g. Nexperia)**: Total lead-span width is symbol **HE** (correct Width, ~2.5mm), while symbol **E** represents only the body width (~1.3mm, ignore).
    *   **JEDEC Standard**: Total lead-span width is symbol **E** (correct Width, ~2.5mm), while symbol **E1** represents only the body width (~1.3mm, ignore).
    The prompt injects a **symbol resolution algorithm** instructing the LLM to check for both symbols (e.g. if both HE and E are present, extract HE as Width and ignore E), ensuring seamless adaptation to JEDEC/JEITA drawings.
4.  **Worst-Case Maximization**:
    Defines strict parsing rules: when encountering a tolerance range or nominal limits (Nominal ± Tolerance), the system mathematically calculates and extracts the worst-case maximum value (`Nominal + Tolerance`) to satisfy robust PCB clearance designs.
